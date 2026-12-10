import logging

from flask import Flask

from . import db


def create_app(trading=False):
    """trading=False -> v1 (read-only analysis site). trading=True -> v2 adds the Kalshi trading screen."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    db.init_db()
    app = Flask(__name__, template_folder="web/templates", static_folder="web/static")
    from .web.routes import bp, register_filters
    app.register_blueprint(bp)
    register_filters(app)
    app.config["TRADING_ENABLED"] = trading
    if trading:
        from .trading.web import bp as trading_bp
        app.register_blueprint(trading_bp)

    @app.context_processor
    def _trading_flag():
        return {"trading_enabled": trading}
    return app
