# config.example.py - 配置模板
# 复制到仓库根目录: cp etc/config.example.py config.py
# 运行时配置以仓库根目录 config.py 为准；未配置项使用代码内安全默认值

import os


def _project_root() -> str:
    d = os.path.dirname(os.path.abspath(__file__))
    return os.path.dirname(d) if os.path.basename(d) == "etc" else d


_ROOT = _project_root()

# ================= 必填配置 =================

# 1. 阿里通义千问 API Key（仅保存在本机 config.py，勿提交到仓库）
MY_API_KEY = ""

# 2. 你想要索引的根目录（支持单个路径或路径列表）
# 单目录: TARGET_DIR = "/path/to/your/documents"
# 多目录: TARGET_DIR = ["/path/to/docs", "/path/to/projects"]
TARGET_DIR = "/path/to/your/documents"

# 只索引路径中包含这些词的文件（空列表 [] 则索引全部）
INDEX_ONLY_KEYWORDS = []

# 扫描时整目录跳过的名字（依赖目录与构建产物）。
# 为什么要排除：这些目录里全是机器生成的文件，索引它们既消耗 embedding token，
# 又会把噪声写进检索结果。以 "." 开头的隐藏目录无论是否列出都会被跳过。
INDEX_EXCLUDE_DIRS = [
    "node_modules",
    "dist",
    "build",
    "target",
    "vendor",
    "__pycache__",
    ".venv",
    "venv",
    ".next",
    ".cache",
]

# 3. [可选] 是否启用 MWeb 数据源
# - 不安装 MWeb / 不需要检索 MWeb 内容：请保持 False（推荐）
# - 需要检索 MWeb：设为 True，并配置 MWEB_DIR / MWEB_EXPORT_SCRIPT
ENABLE_MWEB = False

# 4. [可选] MWeb 笔记配置（仅在 ENABLE_MWEB=True 时生效）
# MWEB_LIBRARY_PATH: MWeb数据库目录（留空则默认 macOS 标准路径）
# MWEB_DIR: 导出的 Markdown 文件存放地（留空则默认为内置的 data/mweb_export）
MWEB_LIBRARY_PATH = ""
MWEB_DIR = ""

# [可选] 服务监听地址与端口（用于本地域名等）
# HOST: "127.0.0.1" 仅本机；"0.0.0.0" 允许局域网访问。配合 /etc/hosts 可绑定本地域名
# PORT: 默认 8000；若改为 80 需 root 或反向代理
# HOST = "127.0.0.1"
# PORT = 8000

# 说明：若 MY_API_KEY 或 TARGET_DIR 未配置，搜索或索引会显式报错，这是预期行为

# [可选] Skills / HTTP 客户端：/api/file/read 单次读取正文的最大字节数（防止一次读入过大文件）
API_MAX_READ_BYTES = 524288

# 增量索引状态数据库
INDEX_STATE_DB = os.path.join(_ROOT, "data", "index_state.db")

# 扫描缓存：未变更文件跳过解析
SCAN_CACHE_PATH = os.path.join(_ROOT, "data", "scan_cache.db")


# ================= 高级配置 =================

PERSIST_DIRECTORY = os.path.join(_ROOT, "data", "chroma_db")
SPARSE_INDEX_PATH = os.path.join(_ROOT, "data", "sparse_index.db")
REBUILD_CHECKPOINT_PATH = os.path.join(_ROOT, "data", "rebuild_checkpoint.db")
REBUILD_STAGING_PATH = os.path.join(_ROOT, "data", "rebuild_staging.db")
INDEX_RUN_LOCK_PATH = os.path.join(_ROOT, "data", "index_run.lock")

# 索引重建（v4）
EMBEDDING_MODEL = "text-embedding-v4"
EMBEDDING_DIMENSIONS = 1024
EMBEDDING_DOCUMENT_TEXT_TYPE = "document"
EMBEDDING_QUERY_TEXT_TYPE = "query"
EMBED_VECTOR_STORAGE_FORMAT = "blob_float16"
# text-embedding-v4 中国内地官方限速（v1~v4 共用）：RPS 30、TPM 1,200,000（仅输入 Token）
# 见 https://help.aliyun.com/zh/model-studio/rate-limit ；客户端默认略低于官方上限以留余量
EMBED_RATE_RPS_LIMIT = 28
EMBED_RATE_TPM_LIMIT = 1100000
EMBED_MAX_INFLIGHT = 6
EMBED_RETRY_MAX = 5
EMBED_BACKOFF_BASE_MS = 500
EMBED_BACKOFF_MAX_MS = 60000
TITLE_PATH_MAX_DEPTH = 3
TITLE_PATH_MAX_ITEM_CHARS = 120
TITLE_PATH_MAX_CHARS = 256
SKIP_AUX_CHUNKS_FOR_SHORT_FILES = False

# Sparse 写入（与 Dense/API 批次解耦）
SPARSE_INDEX_BATCH_SIZE = 5000
SPARSE_CHECKPOINT_INTERVAL = 5000
SPARSE_TOKENIZE_WORKERS = 0
SPARSE_BULK_PRAGMA_FAST = True
# 兼容保留：contentless 写入始终按 rowid 清理旧 FTS 行（O(log N)），此开关不再跳过删除。
SPARSE_SKIP_FTS_DELETE_ON_FRESH = True

# Dense 写入（embedding/写入外层批大小，实际上限 50；与 Sparse / Embedding API 批次解耦）
INDEXER_BATCH_SIZE = 50

CHUNK_SIZE = 500
CHUNK_OVERLAP = 80
MAX_CONTENT_LENGTH = 20000
# 搜索超时秒数；设为 0 表示关闭搜索超时控制，但仍保留单飞执行与繁忙保护
SEARCH_TIMEOUT_SECONDS = 30
SEARCH_TOP_K = 250
SCORE_THRESHOLD = 0.35
EMBEDDING_CACHE_PATH = os.path.join(_ROOT, "data", "embedding_cache.db")

POSITION_WEIGHTS = {
    "filename": 0.60,
    "heading":  0.80,
    "content":  1.00,
}
KEYWORD_FREQ_BONUS = 0.03

TEXT_EXTENSIONS = {
    '.txt', '.md', '.py', '.js', '.json', '.html', '.css', '.c', '.cpp',
    '.h', '.java', '.go', '.ts', '.vue', '.sql', '.sh', '.yaml', '.xml',
    '.csv', '.log', '.ini', '.cfg', '.toml', '.rst', '.r', '.rb', '.php',
}
OFFICE_EXTENSIONS = {'.pdf', '.docx', '.xlsx', '.pptx'}
MEDIA_EXTENSIONS = {
    '.key', '.jpg', '.jpeg', '.png', '.gif', '.bmp', '.svg', '.webp',
    '.mp4', '.mov', '.avi', '.mkv', '.mp3', '.wav', '.m4a', '.tiff',
    '.heic', '.flac', '.aac', '.ogg', '.wmv', '.zip', '.rar', '.7z',
    '.dmg', '.iso', '.exe', '.app', '.sketch', '.fig', '.psd', '.ai',
}
SUPPORTED_EXTENSIONS = TEXT_EXTENSIONS | OFFICE_EXTENSIONS | MEDIA_EXTENSIONS

# ================= 智能对话搜索配置 =================
# 说明：已配置 MY_API_KEY / DASHSCOPE_API_KEY 时，Web 搜索默认走意图识别 + 混合检索；
# 未配置 Key 时前端自动使用普通关键词/语义混合接口。

# 信任前置代理网关获取真实 IP (例如 Nginx 的 X-Forwarded-For)
TRUST_PROXY = False

# 意图识别所用的大模型（推荐支持 JSON Mode 的轻量模型；调用侧会 enable_thinking=False）
NL_INTENT_MODEL = "qwen3.7-flash"

# 解读长文本返回结构的大模型（可与意图模型相同）
SEARCH_INTERPRET_MODEL = "qwen3.7-flash"

# 模型超时时间配置（秒）
NL_TIMEOUT_SEC = 10
INTERPRET_TIMEOUT_SEC = 20


def get_target_dirs():
    """Return list of target directories to index."""
    t = TARGET_DIR
    if isinstance(t, (list, tuple)):
        return [str(d).rstrip("/") for d in t if d]
    return [str(t).rstrip("/")] if t else []

# 稠密检索后端："flat"（默认）或 "chroma"（回退）
DENSE_BACKEND = "flat"
