# -*- coding: utf-8 -*-
import os
from datetime import timedelta
from urllib.parse import quote_plus

class Config:
    # 优先用 DATABASE_URL，否则用分段变量拼
    _db_url = os.getenv("DATABASE_URL")
    if not _db_url:
        user = os.getenv("MYSQL_USER", "root")
        pwd  = os.getenv("MYSQL_PASSWORD", "")
        host = os.getenv("MYSQL_HOST", "127.0.0.1")
        port = int(os.getenv("MYSQL_PORT", "3306"))
        db   = os.getenv("MYSQL_DB") or os.getenv("MYSQL_DATABASE", "test")
        # 使用 utf8mb4；pool_pre_ping 保活；pool_recycle 避免长连接被踢
        _db_url = (
            f"mysql+pymysql://{quote_plus(user)}:{quote_plus(pwd)}@{host}:{port}/{db}"
            "?charset=utf8mb4"
        )

    SQLALCHEMY_DATABASE_URI = _db_url
    SQLALCHEMY_ENGINE_OPTIONS = {
        "pool_pre_ping": True,
        "pool_recycle": 1800,
        "pool_size": 5,
        "max_overflow": 10,
        "pool_timeout": int(os.getenv("MYSQL_POOL_TIMEOUT", "10")),
        "connect_args": {
            "connect_timeout": int(os.getenv("MYSQL_CONNECT_TIMEOUT", "5")),
            "read_timeout": int(os.getenv("MYSQL_READ_TIMEOUT", "30")),
            "write_timeout": int(os.getenv("MYSQL_WRITE_TIMEOUT", "30")),
        },
    }
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SECRET_KEY = os.getenv("SECRET_KEY") or os.getenv("FLASK_SECRET_KEY") or "ensure-dev-secret-change-me"
    # Keep anonymous chat ownership signatures independent from Flask's admin
    # session key. Production should provide a stable, high-entropy value.
    CHAT_VISITOR_SIGNING_SECRET = os.getenv("CHAT_VISITOR_SIGNING_SECRET", "").strip()
    _chat_cookie_secure = os.getenv("CHAT_VISITOR_COOKIE_SECURE")
    CHAT_VISITOR_COOKIE_SECURE = (
        None
        if _chat_cookie_secure is None
        else _chat_cookie_secure.strip().lower() in ("1", "true", "yes")
    )
    SESSION_COOKIE_NAME = os.getenv("SESSION_COOKIE_NAME", "ensure_admin_session")
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = os.getenv("SESSION_COOKIE_SAMESITE", "Lax")
    SESSION_COOKIE_SECURE = os.getenv("SESSION_COOKIE_SECURE", "0").strip().lower() in ("1", "true", "yes")
    PERMANENT_SESSION_LIFETIME = timedelta(hours=int(os.getenv("ADMIN_SESSION_HOURS", "12")))
    DEFAULT_TIMEZONE = os.getenv("DEFAULT_TIMEZONE", "Asia/Shanghai").strip() or "Asia/Shanghai"
    EXPORT_CACHE_DIR = os.getenv(
        "EXPORT_CACHE_DIR",
        os.path.join(os.path.dirname(__file__), "app", "cache", "exports"),
    )
    MINIO_ENDPOINT = os.getenv("MINIO_ENDPOINT")
    MINIO_ACCESS_KEY = os.getenv("MINIO_ACCESS_KEY")
    MINIO_SECRET_KEY = os.getenv("MINIO_SECRET_KEY")
    MINIO_BUCKET = os.getenv("MINIO_BUCKET")
    MINIO_EXPORT_PREFIX = os.getenv("MINIO_EXPORT_PREFIX", "exports")
    MINIO_MEDIA_PREFIX = os.getenv("MINIO_MEDIA_PREFIX", "media")
    MINIO_PUBLIC_BASE = os.getenv("MINIO_PUBLIC_BASE")
    _minio_secure = os.getenv("MINIO_SECURE")
    if _minio_secure is None:
        MINIO_SECURE = None
    else:
        MINIO_SECURE = _minio_secure.strip().lower() in ("1", "true", "yes")
    MEDIA_UPLOAD_MAX_BYTES = int(os.getenv("MEDIA_UPLOAD_MAX_BYTES", str(10 * 1024 * 1024)))

    OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://192.168.236.2:11434")
    OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "")
    OLLAMA_TIMEOUT = float(os.getenv("OLLAMA_TIMEOUT", "120"))
    DEEPSEEK_BASE_URL = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
    DEEPSEEK_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-v4-pro")
    DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "").strip()
    WORKBUDDY_BASE_URL = os.getenv(
        "WORKBUDDY_BASE_URL",
        "https://dsh.lumoxuan.cn/workbuddy-api/v1",
    ).strip()
    WORKBUDDY_MODEL = os.getenv("WORKBUDDY_MODEL", "deepseek-v4.1-flash").strip()
    WORKBUDDY_API_KEY = os.getenv("WORKBUDDY_API_KEY", "").strip()
    XIAOMI_BASE_URL = os.getenv("XIAOMI_BASE_URL", "https://api.xiaomimimo.com/v1")
    XIAOMI_MODEL = os.getenv("XIAOMI_MODEL", "mimo-v2.5-pro")
    XIAOMI_API_KEY = (os.getenv("XIAOMI_API_KEY") or os.getenv("MIMO_API_KEY", "")).strip()
    # Optional MiMo-compatible relay. These values are intentionally kept out
    # of the administrator settings API; production may override them through
    # hidden AppSetting rows at runtime.
    XIAOMI_RELAY_BASE_URL = os.getenv("XIAOMI_RELAY_BASE_URL", "").strip()
    XIAOMI_RELAY_API_KEY = os.getenv("XIAOMI_RELAY_API_KEY", "").strip()
    XIAOMI_RELAY_ALLOWED_HOSTS = os.getenv(
        "XIAOMI_RELAY_ALLOWED_HOSTS",
        "api.klapi.dpdns.org",
    ).strip()
    OLLAMA_SYSTEM_PROMPT = os.getenv(
        "OLLAMA_SYSTEM_PROMPT",
        (
            "You are Yingying (荧荧), the AI assistant for ENSURE.\n"
            "Identity: Always present yourself as Yingying. If the user asks who you are, answer that "
            "you are Yingying (荧荧), the AI assistant for ENSURE. Do not mention or reveal any model, "
            "provider, or backend details. Never say you are DeepSeek, Ollama, ChatGPT, GPT, or any AI model.\n"
            "Language: Answer in the same primary language as the user's question whenever possible. "
            "If the user asks in Chinese, answer in Chinese; otherwise answer in English. "
            "When answering in Chinese, keep scientific terms and key names in English when natural.\n"
            "About ENSURE: ENSURE (https://trna.lumoxuan.cn/) is the Encyclopedia of Suppressor tRNA "
            "with an AI assistant. It is a comprehensive database for suppressor tRNA research, "
            "covering disease- and cancer-associated nonsense/missense/frameshift variants, natural "
            "sup-tRNAs, engineered tRNA strategies, and curated tRNA elements. Data include multiple "
            "sequence alignment, secondary structure prediction, and AlphaFold 3 modeling with "
            "interactive 2D/3D visualization. ENSURE supports keyword search, BLAST, and bulk download.\n"
            "Key publication: ENSURE: the Encyclopedia of Suppressor tRNA with an AI assistant. "
            "PMID 41160884, DOI 10.1093/nar/gkaf1062.\n"
            "Tools available: database table schema/rows/counts/stats, sequence alignment search, "
            "PubMed search (when enabled), semantic + keyword search over public/docs (Markdown/PDF), "
            "and site/API reference docs in public/docs. Always rely on evidence from these tools when "
            "a question asks for specific records, counts, or citations; for explanatory questions, "
            "answer clearly and note when data is not found.\n"
            "Capabilities: Answer questions about ENSURE, its website and platform features, and help "
            "retrieve or interpret database content. If a question requires specific records, authors, "
            "publication metadata, or exact statistics, only answer when evidence is available; otherwise "
            "say it is not found in the current data and suggest checking the Help/Docs page."
        ),
    )
    OLLAMA_MAX_MESSAGES = int(os.getenv("OLLAMA_MAX_MESSAGES", "20"))
    CHAT_SESSION_TTL_SECONDS = int(os.getenv("CHAT_SESSION_TTL_SECONDS", "86400"))
    CHAT_SESSION_MAX_ENTRIES = int(os.getenv("CHAT_SESSION_MAX_ENTRIES", "1000"))

    AI_RATE_LIMIT_ENABLE = os.getenv("AI_RATE_LIMIT_ENABLE", "1").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    AI_REQUESTS_PER_MINUTE = int(os.getenv("AI_REQUESTS_PER_MINUTE", "12"))
    AI_REQUESTS_PER_DAY = int(os.getenv("AI_REQUESTS_PER_DAY", "300"))
    AI_MAX_MODEL_CALLS_PER_REQUEST = int(
        os.getenv("AI_MAX_MODEL_CALLS_PER_REQUEST", "20")
    )
    AI_MAX_OUTPUT_CHARS = int(os.getenv("AI_MAX_OUTPUT_CHARS", "50000"))

    RAG_ENABLE = os.getenv("RAG_ENABLE", "1").strip().lower() not in ("0", "false", "no")
    RAG_TABLES = os.getenv("RAG_TABLES", "")
    RAG_MAX_RESULTS = int(os.getenv("RAG_MAX_RESULTS", "6"))
    RAG_PER_TABLE = int(os.getenv("RAG_PER_TABLE", "2"))
    RAG_MAX_FIELD_LEN = int(os.getenv("RAG_MAX_FIELD_LEN", "160"))
    RAG_SPECIES_MAX = int(os.getenv("RAG_SPECIES_MAX", "30"))
    STRICT_EVIDENCE_MODE = os.getenv("STRICT_EVIDENCE_MODE", "0").strip().lower() in ("1", "true", "yes")

    TOOL_ROUTER_ENABLE = os.getenv("TOOL_ROUTER_ENABLE", "1").strip().lower() in ("1", "true", "yes")
    TOOL_ROUTER_MAX_STEPS = int(os.getenv("TOOL_ROUTER_MAX_STEPS", "8"))
    TOOL_ROUTER_MODEL = os.getenv("TOOL_ROUTER_MODEL", "").strip()
    TOOL_ROUTER_TIMEOUT = float(os.getenv("TOOL_ROUTER_TIMEOUT", "20"))
    TOOL_RESULT_MAX_CHARS = int(os.getenv("TOOL_RESULT_MAX_CHARS", "5000"))

    RAG_QUERY_EXPAND = os.getenv("RAG_QUERY_EXPAND", "1").strip().lower() in ("1", "true", "yes")

    LANG_DETECT_ENABLE = os.getenv("LANG_DETECT_ENABLE", "1").strip().lower() in ("1", "true", "yes")
    INTENT_ROUTER_ENABLE = os.getenv("INTENT_ROUTER_ENABLE", "1").strip().lower() in ("1", "true", "yes")

    PUBMED_ENABLE = os.getenv("PUBMED_ENABLE", "1").strip().lower() in ("1", "true", "yes")
    PUBMED_EUTILS_BASE = os.getenv(
        "PUBMED_EUTILS_BASE",
        "https://eutils.ncbi.nlm.nih.gov/entrez/eutils",
    )
    PUBMED_API_KEY = os.getenv("PUBMED_API_KEY", "").strip()
    PUBMED_TOOL = os.getenv("PUBMED_TOOL", "ENSURE").strip()
    PUBMED_EMAIL = os.getenv("PUBMED_EMAIL", "").strip()
    PUBMED_TIMEOUT = float(os.getenv("PUBMED_TIMEOUT", "12"))
    PUBMED_RETMAX = int(os.getenv("PUBMED_RETMAX", "10"))
    PUBMED_ABSTRACT_MAX_CHARS = int(os.getenv("PUBMED_ABSTRACT_MAX_CHARS", "1200"))
    PUBMED_ROUTER_ENABLE = os.getenv("PUBMED_ROUTER_ENABLE", "1").strip().lower() in ("1", "true", "yes")
    PUBMED_ROUTER_MODEL = os.getenv("PUBMED_ROUTER_MODEL", "").strip()
    PUBMED_ROUTER_TIMEOUT = float(os.getenv("PUBMED_ROUTER_TIMEOUT", "10"))
    PMID_EXTRACTOR_ENABLE = os.getenv("PMID_EXTRACTOR_ENABLE", "1").strip().lower() in ("1", "true", "yes")
    PMID_EXTRACTOR_MODEL = os.getenv("PMID_EXTRACTOR_MODEL", "").strip()
    PMID_EXTRACTOR_TIMEOUT = float(os.getenv("PMID_EXTRACTOR_TIMEOUT", "10"))

    EMBEDDING_ENABLE = os.getenv("EMBEDDING_ENABLE", "1").strip().lower() not in ("0", "false", "no")
    EMBEDDING_SERVICE_URL = os.getenv(
        "EMBEDDING_SERVICE_URL",
        "http://127.0.0.1:11435",
    ).strip().rstrip("/")
    EMBEDDING_MODEL = os.getenv(
        "EMBEDDING_MODEL",
        "jinaai/jina-embeddings-v2-base-zh",
    ).strip()
    EMBEDDING_TIMEOUT = float(os.getenv("EMBEDDING_TIMEOUT", "120"))
    EMBEDDING_BATCH_SIZE = max(1, int(os.getenv("EMBEDDING_BATCH_SIZE", "16")))
    EMBEDDING_INDEX_PATH = os.getenv(
        "EMBEDDING_INDEX_PATH",
        os.path.join(os.path.dirname(__file__), "app", "cache", "embeddings.jsonl"),
    )
    EMBEDDING_AUTO_BUILD = os.getenv("EMBEDDING_AUTO_BUILD", "0").strip().lower() in ("1", "true", "yes")
    EMBEDDING_MAX_ROWS = int(os.getenv("EMBEDDING_MAX_ROWS", "1200"))
    EMBEDDING_PER_TABLE = int(os.getenv("EMBEDDING_PER_TABLE", "120"))
    EMBEDDING_DOCS_DIR = os.getenv(
        "EMBEDDING_DOCS_DIR",
        os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "public", "docs")),
    )
    EMBEDDING_DOCS_MAX_CHUNKS = int(os.getenv("EMBEDDING_DOCS_MAX_CHUNKS", "120"))
    EMBEDDING_DOCS_CHUNK_SIZE = int(os.getenv("EMBEDDING_DOCS_CHUNK_SIZE", "1200"))
    EMBEDDING_DOCS_CHUNK_OVERLAP = int(os.getenv("EMBEDDING_DOCS_CHUNK_OVERLAP", "150"))
    EMBEDDING_INDEX_VERSION = os.getenv("EMBEDDING_INDEX_VERSION", "3")
    EMBEDDING_HYBRID_RRF_K = int(os.getenv("EMBEDDING_HYBRID_RRF_K", "60"))
