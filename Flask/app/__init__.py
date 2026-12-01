# -*- coding: utf-8 -*-
from flask import Flask
from dotenv import load_dotenv
from flask_sqlalchemy import SQLAlchemy
from flask_migrate import Migrate
import os
import logging

db = SQLAlchemy()
migrate = Migrate()

def create_app() -> Flask:
    # 读取 .env
    load_dotenv()

    app = Flask(__name__)
    app.config.from_object("config.Config")
    app.config.update(JSON_AS_ASCII=False)

    # Flask 的 logger 默认继承 root 的 WARNING 级别，会吞掉应用自己的 INFO
    # 日志（例如访客问答的模型轮换记录）。这里显式放开到 INFO。
    app.logger.setLevel(logging.INFO)

    # 初始化 DB/Migrate
    db.init_app(app)
    migrate.init_app(app, db)

    with app.app_context():
        from .admin import ensure_admin_tables
        from .settings_store import ensure_default_app_settings
        ensure_admin_tables()
        ensure_default_app_settings()

    # 注册路由
    from .routes import bp as routes_bp
    app.register_blueprint(routes_bp)

    if os.getenv("EXPORT_WARM_ON_START", "").lower() in ("1", "true", "yes"):
        from .routes import start_export_warmup
        tables = os.getenv("EXPORT_WARM_TABLES")
        if tables:
            tables = [t.strip() for t in tables.split(",") if t.strip()]
        formats = os.getenv("EXPORT_WARM_FORMATS")
        if formats:
            formats = [f.strip() for f in formats.split(",") if f.strip()]
        start_export_warmup(app, tables, formats)

    return app

# 给 Alembic 使用（flask db 命令要能找到 db 和 models）
from . import models  # noqa: F401
