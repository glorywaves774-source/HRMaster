from app.extensions import db

role_permissions = db.Table(
    "role_permissions",
    db.Column("role_id", db.Integer, db.ForeignKey("roles.id", ondelete="CASCADE"), primary_key=True),
    db.Column("permission_id", db.Integer, db.ForeignKey("permissions.id", ondelete="CASCADE"), primary_key=True),
)


class Permission(db.Model):
    __tablename__ = "permissions"

    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(80), nullable=False, unique=True)
    module = db.Column(db.String(40), nullable=False)
    description = db.Column(db.String(255), nullable=False)

    def __repr__(self):
        return f"<Permission {self.key}>"


class Role(db.Model):
    """System roles (seeded from app.security.permissions). Organization-defined custom
    roles are planned; they will add a nullable organization_id."""

    __tablename__ = "roles"

    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(40), nullable=False, unique=True)
    name = db.Column(db.String(80), nullable=False)
    scope = db.Column(db.String(20), nullable=False)  # "platform" | "organization"
    description = db.Column(db.String(255))
    rank = db.Column(db.Integer, nullable=False, default=100)  # lower = more senior
    permissions = db.relationship("Permission", secondary=role_permissions, lazy="selectin", order_by="Permission.key")

    __table_args__ = (db.CheckConstraint("scope IN ('platform', 'organization')", name="scope_valid"),)

    @property
    def permission_keys(self):
        return {p.key for p in self.permissions}

    def __repr__(self):
        return f"<Role {self.key}>"
