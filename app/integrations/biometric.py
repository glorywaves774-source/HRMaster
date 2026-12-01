"""Biometric / time-clock integration framework (Stage 6).

Devices do not share one protocol, so each source has an adapter that turns its payload
into normalized punches ``(biometric_id, aware_utc_datetime, direction, raw_line)``.
Everything after that (deduplication, employee matching, attendance calculation) is
shared in ``app.services.attendance.ingest_punches``.

Adapters
--------
* ``ZKTecoADMSAdapter`` – ZKTeco and compatible terminals using the ADMS / "iclock"
  push protocol (device POSTs ``/iclock/cdata?SN=<serial>&table=ATTLOG`` with
  tab-separated lines ``PIN  YYYY-MM-DD HH:MM:SS  STATUS  VERIFY ...``). Implemented
  from the published protocol; **verify with your device model and firmware before
  production** — firmwares differ in status codes and optional fields.
* ``JSONAPIAdapter`` – generic REST endpoint for any device, middleware or vendor cloud
  (Hikvision, Suprema BioStar, etc. via a small forwarder): POST JSON with a device
  token.
* ``CSVAdapter`` – file import of attendance logs exported from device software.

Local times from devices are interpreted in the organization's time zone.
"""
import csv
import io
from datetime import datetime, timezone

# ZKTeco attendance status codes (common firmware mapping)
ZK_STATUS = {"0": "in", "1": "out", "2": "break_out", "3": "break_in", "4": "in", "5": "out"}
DIRECTION_WORDS = {
    "in": "in", "i": "in", "checkin": "in", "check-in": "in", "check in": "in", "0": "in", "c/in": "in",
    "out": "out", "o": "out", "checkout": "out", "check-out": "out", "check out": "out", "1": "out", "c/out": "out",
    "break_out": "break_out", "break out": "break_out", "break_in": "break_in", "break in": "break_in",
}
TIME_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M",
                "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M")


class AdapterError(ValueError):
    pass


def parse_local(value, tz):
    """Parse a timestamp; naive values are local to the organization."""
    value = (value or "").strip()
    if not value:
        raise AdapterError("missing timestamp")
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        dt = None
        for fmt in TIME_FORMATS:
            try:
                dt = datetime.strptime(value, fmt)
                break
            except ValueError:
                continue
        if dt is None:
            raise AdapterError(f"unrecognised timestamp '{value[:40]}'")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(timezone.utc)


def clean_id(value):
    v = (value or "").strip()
    if not v or len(v) > 40:
        raise AdapterError("missing or invalid user id")
    return v


class ZKTecoADMSAdapter:
    name = "zkteco_adms"

    @staticmethod
    def parse_attlog(body: str, tz):
        punches, errors = [], []
        for n, line in enumerate((body or "").splitlines(), 1):
            if not line.strip():
                continue
            parts = line.split("\t")
            try:
                if len(parts) < 2:
                    raise AdapterError("expected PIN<TAB>timestamp")
                status = parts[2].strip() if len(parts) > 2 else ""
                punches.append((clean_id(parts[0]), parse_local(parts[1], tz), ZK_STATUS.get(status, "unknown"),
                                line.strip()))
            except AdapterError as e:
                errors.append(f"line {n}: {e}")
        return punches, errors

    @staticmethod
    def handshake(serial):
        # Minimal server options; devices then push ATTLOG records in near real time.
        return "\n".join([
            f"GET OPTION FROM: {serial}", "ATTLOGStamp=None", "OPERLOGStamp=9999", "ATTPHOTOStamp=None",
            "ErrorDelay=30", "Delay=10", "TransTimes=00:00;14:05", "TransInterval=1",
            "TransFlag=TransData AttLog", "TimeZone=0", "Realtime=1", "Encrypt=None", ""])


class JSONAPIAdapter:
    name = "api"

    @staticmethod
    def parse(payload, tz):
        if not isinstance(payload, dict) or not isinstance(payload.get("punches"), list):
            raise AdapterError('Body must be JSON: {"punches": [{"user_id": "...", "timestamp": "...", "direction": "in"}]}')
        if len(payload["punches"]) > 5000:
            raise AdapterError("At most 5000 punches per request.")
        punches, errors = [], []
        for n, item in enumerate(payload["punches"], 1):
            try:
                if not isinstance(item, dict):
                    raise AdapterError("each punch must be an object")
                d = DIRECTION_WORDS.get(str(item.get("direction", "")).strip().lower(), "unknown")
                punches.append((clean_id(str(item.get("user_id", ""))), parse_local(str(item.get("timestamp", "")), tz),
                                d, str(item)[:255]))
            except AdapterError as e:
                errors.append(f"item {n}: {e}")
        return punches, errors


class CSVAdapter:
    name = "csv"
    ID_COLS = ("biometric_id", "user_id", "userid", "pin", "ac-no.", "ac-no", "enroll_id", "enrollid", "badge", "id",
               "employee_number", "staff_no")
    TIME_COLS = ("timestamp", "time", "datetime", "punch_time", "checktime", "date_time")
    DATE_COLS = ("date",)
    CLOCK_COLS = ("clock", "hour", "time_only")
    DIR_COLS = ("direction", "status", "state", "type", "check_type", "in_out")

    @classmethod
    def parse(cls, data: bytes, tz, number_map=None):
        """number_map: optional {employee_number: biometric_id} so files keyed by employee
        number also work."""
        text = data.decode("utf-8-sig", errors="replace")
        sample = text[:2048]
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel
        reader = csv.DictReader(io.StringIO(text), dialect=dialect)
        if not reader.fieldnames:
            raise AdapterError("The file has no header row.")
        cols = {f.strip().lower(): f for f in reader.fieldnames if f}
        pick = lambda names: next((cols[n] for n in names if n in cols), None)
        id_col, ts_col = pick(cls.ID_COLS), pick(cls.TIME_COLS)
        date_col, clock_col, dir_col = pick(cls.DATE_COLS), pick(cls.CLOCK_COLS), pick(cls.DIR_COLS)
        if not id_col or not (ts_col or (date_col and clock_col)):
            raise AdapterError("Columns needed: an id column (e.g. biometric_id or employee_number) and a timestamp "
                               "column (or separate date and clock columns).")
        by_number = id_col.strip().lower() in ("employee_number", "staff_no")
        punches, errors = [], []
        for n, row in enumerate(reader, 2):
            if n > 200_001:
                errors.append("Stopped after 200,000 rows.")
                break
            try:
                ident = clean_id(row.get(id_col))
                if by_number:
                    if not number_map or ident.upper() not in number_map:
                        raise AdapterError(f"unknown employee number {ident}")
                    ident = number_map[ident.upper()]
                ts_raw = row.get(ts_col) if ts_col else f"{row.get(date_col, '')} {row.get(clock_col, '')}"
                d = DIRECTION_WORDS.get(str(row.get(dir_col, "") if dir_col else "").strip().lower(), "unknown")
                punches.append((ident, parse_local(ts_raw, tz), d, ",".join(str(v) for v in row.values())[:255]))
            except AdapterError as e:
                errors.append(f"row {n}: {e}")
        return punches, errors
