import os

from flask import Flask

from forge.database import init_db
from forge.routes import main_bp


def create_app(test_config=None):
    app = Flask(__name__)
    app.config.from_mapping(
        DATABASE_URL=os.environ.get("DATABASE_URL"),
        DATABASE_PASSWORD_FILE=os.environ.get("DATABASE_PASSWORD_FILE"),
    )
    if test_config is not None:
        app.config.update(test_config)
    init_db(app)
    app.register_blueprint(main_bp)
    return app
