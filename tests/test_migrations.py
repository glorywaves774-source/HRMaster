"""Migrations must build the full schema from scratch and match the models exactly."""
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from flask_migrate import downgrade, upgrade

from app import create_app
from app.extensions import db


def test_migrations_upgrade_downgrade_and_match_models(tmp_path):
    url = f"sqlite:///{tmp_path / 'mig.db'}"
    app = create_app("testing", SQLALCHEMY_DATABASE_URI=url)
    with app.app_context():
        upgrade()
        with db.engine.connect() as conn:
            diff = compare_metadata(MigrationContext.configure(conn, opts={"compare_type": True}), db.metadata)
        assert diff == [], f"Models and migrations differ: {diff}"
        downgrade(revision="base")
        upgrade()
