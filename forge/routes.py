from flask import Blueprint, current_app, jsonify
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError


main_bp = Blueprint("main", __name__)


@main_bp.route("/")
def home():
    return "Forge is running!"


@main_bp.route("/health")
def health():
    return jsonify({"status": "healthy"})


@main_bp.route("/ready")
def ready():
    engine = current_app.extensions["db_engine"]
    if engine is None:
        return jsonify({"status": "not_ready"}), 503
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except SQLAlchemyError:
        current_app.logger.warning("Database readiness probe failed")
        return jsonify({"status": "not_ready"}), 503
    return jsonify({"status": "ready"})
