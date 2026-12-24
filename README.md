# Enterprise RAG Service

企业知识库问答服务（RAG）。上传文档 → 后台异步解析入库 → 向量检索 → 调用 DeepSeek 生成带引用的回答。

- 后端框架：FastAPI（异步）
- 向量库：Chroma（本地持久化，余弦相似度）
- 元数据库：PostgreSQL（SQLAlchemy async + asyncpg）
- 任务队列：Redis（List 结构，`RPUSH` / `BRPOP`）
- 嵌入模型：BGE-small-zh-v1.5（sentence-transformers，本地加载）
- 大模型：DeepSeek（通过 LangChain `ChatOpenAI` 调用）

---

## 目录结构

```
backend/
├── app/
│   ├── main.py                 # FastAPI 入口：路由注册、CORS、启动 Worker
│   ├── config.py               # 配置加载（config.yaml + .env 环境变量替换）
│   ├── api/
│   │   ├── ingest.py           # 文档上传
│   │   ├── query.py            # 问答 / 检索
│   │   └── documents.py        # 文档管理
│   ├── core/
│   │   ├── db.py               # PG 引擎 / Session / 建表
│   │   ├── queue.py            # Redis 队列：发布任务 + 消费循环（含重试/死信）
│   │   ├── pipeline.py         # 入库管道编排：解析→清洗→切分→嵌入→入库→回写状态
│   │   ├── parsers.py          # .md / .docx / .pdf 解析
│   │   ├── cleaner.py          # 文本清洗（页眉页脚、空行、OCR 噪音）
│   │   ├── splitter.py         # 按 ## / ### 章节 + 滑动窗口切分
│   │   ├── embedder.py         # BGE 模型封装（异步包装，线程池执行）
│   │   ├── store.py            # Chroma 封装：upsert / query / delete
│   │   ├── generator.py        # DeepSeek 调用 + Prompt 模板 + 引用提取
│   │   └── logging.py          # 日志配置（控制台 + 滚动文件 + 错误日志）
│   └── models/
│       └── document.py         # ORM 模型：Document / DocumentVersion
├── data/                       # 运行时数据（已 gitignore）
│   ├── raw/                    # 上传的原始文件
│   ├── chroma_db/              # Chroma 持久化目录
│   └── logs/                   # 日志文件
├── models/bge-small-zh-v1.5/   # 本地嵌入模型
├── config.yaml                 # 服务配置
├── .env                        # 环境变量（DATABASE_URL / REDIS_URL / DEEPSEEK_API_KEY）
├── run.py                      # 启动脚本
├── test_ingest.py              # 单独跑 Worker 消费队列
└── test_query.py               # 直接查 Chroma 调试脚本
```

---

## 快速开始

### 1. 环境要求

- Python >= 3.14
- PostgreSQL（库名默认 `kb`）
- Redis
- 本地嵌入模型目录 `models/bge-small-zh-v1.5/`

### 2. 配置

`.env`（参考）：

```env
DATABASE_URL=postgresql://postgres:postgres@localhost:5432/kb
REDIS_URL=redis://:123456@localhost:6379
DEEPSEEK_API_KEY=sk-xxxxxxxxxxxxxxxx
```

`config.yaml` 中 `${DATABASE_URL}` / `${REDIS_URL}` / `${DEEPSEEK_API_KEY}` 会被替换为对应环境变量值。

### 3. 安装依赖

```bash
uv sync
```

### 4. 启动服务

```bash
python run.py
```

服务默认监听 `0.0.0.0:8000`，启动时会：

1. 初始化日志系统
2. 建表（`Base.metadata.create_all`，开发阶段用，生产建议 Alembic）
3. 启动后台 Worker 协程，监听 Redis 队列 `ingest_tasks`

交互式文档：http://localhost:8000/docs

---

## 接口说明

所有业务接口前缀为 `/api/v1`。

### 健康检查

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/health` | 返回 `{"status": "ok"}` |

---

### 1. 文档上传

**POST** `/api/v1/ingest`

`multipart/form-data` 上传，文件字段名 `file`。

| 参数 | 位置 | 类型 | 必填 | 说明 |
|------|------|------|------|------|
| file | form | UploadFile | 是 | 支持 `.md` / `.docx` / `.pdf` |
| uploader | query | string | 否 | 上传人 |
| dept | query | string | 否 | 所属部门 |

处理流程：校验扩展名 → 计算 SHA-256 去重 → 落盘到 `data/raw/{doc_id}_{filename}` → 写入 PG（status=processing）→ 推送任务到 Redis。

成功响应：

```json
{
  "doc_id": "3c15463b-6d87-4cb9-b581-d5a2a07b863c",
  "status": "processing",
  "message": "文件已接收，后台处理中"
}
```

失败响应（注意：返回 200 + error 字段，不是 HTTP 错误码）：

```json
{ "error": "不支持的文件类型 .txt" }
{ "error": "该文件已存在", "file_hash": "..." }
```

---

### 2. 问答

**POST** `/api/v1/ask`

请求体：

```json
{
  "question": "出差住宿标准是多少？",
  "top_k": 5,
  "distance_threshold": 0.55
}
```

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| question | string | 是 | 1~500 字符 |
| top_k | int | 否 | 1~20，默认取 `config.retrieve.top_k`（5） |
| distance_threshold | float | 否 | 距离阈值，越小越严格，默认 0.55 |

响应：

```json
{
  "answer": "根据《差旅管理制度》……[1]",
  "sources": [
    { "doc_id": "...", "source": "差旅管理制度", "chapter": "第三章 > 3.2 住宿费" }
  ],
  "retrieved_count": 3
}
```

无命中时返回 `answer = "知识库中未找到相关内容。"`，`sources = []`，`retrieved_count = 0`。

---

### 3. 仅检索（调试）

**POST** `/api/v1/retrieve`

请求体同 `/ask`（`question` 必填，`top_k` / `distance_threshold` 可选），不调用 LLM。

响应：

```json
{
  "query": "出差住宿标准是多少？",
  "results": [
    {
      "rank": 1,
      "content": "……",
      "source": "差旅管理制度",
      "chapter": "第三章 > 3.2 住宿费",
      "distance": 0.2314
    }
  ],
  "total": 1
}
```

---

### 4. 文档列表

**GET** `/api/v1/documents`

| 参数 | 类型 | 默认 | 说明 |
|------|------|------|------|
| page | int | 1 | 页码，>= 1 |
| page_size | int | 20 | 每页条数，1~100 |
| status | string | 无 | 按状态过滤：`processing` / `active` / `failed` |

响应：

```json
{
  "total": 12,
  "page": 1,
  "page_size": 20,
  "items": [
    {
      "doc_id": "...",
      "source_name": "差旅管理制度",
      "filename": "差旅管理制度_v2.1.md",
      "version": "v1.0",
      "status": "active",
      "chunk_count": 18,
      "uploader": "zhangsan",
      "dept": "行政部",
      "created_at": "2026-01-01T10:00:00+08:00"
    }
  ]
}
```

---

### 5. 文档详情

**GET** `/api/v1/documents/{doc_id}`

比列表多返回 `updated_at`、`file_hash`、`error_msg`。

错误：`400 invalid doc_id format`（UUID 格式非法）、`404 document not found`。

---

### 6. 查看文档 chunks 预览

**GET** `/api/v1/documents/{doc_id}/chunks`

| 参数 | 类型 | 默认 | 说明 |
|------|------|------|------|
| limit | int | 5 | 1~20，返回前 N 个 chunk |

响应：

```json
{
  "doc_id": "...",
  "chunks_returned": 2,
  "chunks": [
    {
      "chunk_id": "3c15463b-..._C01",
      "chapter": "第三章 > 3.2 住宿费",
      "source": "差旅管理制度",
      "content_preview": "……（超过 150 字截断加 ...）",
      "char_count": 412
    }
  ]
}
```

---

### 7. 重新解析

**POST** `/api/v1/documents/{doc_id}/reparse`

把文档状态置为 `processing` 并重新推送入库任务（会先删除旧 chunks 再写入新的）。

响应：

```json
{ "doc_id": "...", "status": "processing", "message": "已触发重新解析" }
```

错误：`400` / `404` 同上。

---

### 8. 删除文档

**DELETE** `/api/v1/documents/{doc_id}`

同时删除 Chroma 中该 `doc_id` 的所有 chunks 和 PG 中的记录。

响应：

```json
{ "doc_id": "...", "deleted": true }
```

错误：`400` / `404` 同上。

---

## 入库管道

Worker 从 Redis 队列取出任务后，`app/core/pipeline.py::parse_and_ingest` 依次执行：

1. **解析** `parsers.parse_file` — `.md` 直读；`.docx` 标题转 Markdown 并提取表格；`.pdf` 用 pypdf 逐页提取
2. **清洗** `cleaner.clean_markdown` — 统一换行、去页眉页脚、压缩空行、去 OCR 噪音行（标题行不动）
3. **切分** `splitter.split_document` — 按 `##` / `###` 拆章节，章节内按 600 字窗口 + 80 字重叠滑动切分，chunk_id 形如 `{doc_id}_C01`
4. **嵌入** `embedder.embed_batch` — 每个 chunk 按 `{source} | {chapter} | {content}` 拼前缀后批量编码（线程池执行，不阻塞事件循环）
5. **写入 Chroma** — 先按 `doc_id` 删除旧 chunks，再 upsert 新 chunks
6. **回写 PG** — `documents.status = active`、`chunk_count`，并写一条 `document_versions` 记录

失败时 `status = failed` 并写入 `error_msg`。

### 队列与重试

- 队列名：`ingest_tasks`（`config.yaml` 可改）
- 消费循环带 Redis 断线重连（ping 检测 + 2 秒退避）
- 任务异常时自动重新入队，最多重试 3 次（`_retry` 字段计数），超过后移入死信队列 `ingest_tasks:failed`

---

## 配置项（config.yaml）

| 配置段 | 关键项 | 默认值 | 说明 |
|--------|--------|--------|------|
| service | host / port | 0.0.0.0 / 8000 | 服务监听地址 |
| database | url | `${DATABASE_URL}` | PG 连接串（自动转 `postgresql+asyncpg://`） |
| queue | redis_url / queue_name | `${REDIS_URL}` / ingest_tasks | Redis 与队列名 |
| ingest | raw_dir / allowed_extensions | ./data/raw / [.md, .docx, .pdf] | 原始文件目录与允许的扩展名 |
| split | chunk_min_size / chunk_max_size / overlap_size | 200 / 600 / 80 | 切分参数 |
| embed | model_name / device / batch_size | ./models/bge-small-zh-v1.5 / cpu / 16 | 嵌入模型 |
| vector_store | persist_dir / collection_name | ./data/chroma_db / enterprise_kb | Chroma 配置 |
| retrieve | top_k / distance_threshold | 5 / 0.55 | 默认检索参数 |
| llm | model / temperature / max_tokens | deepseek-chat / 0.1 / 800 | DeepSeek 配置 |

---

## 数据模型

### documents 表

| 字段 | 类型 | 说明 |
|------|------|------|
| doc_id | UUID (PK) | 文档 ID |
| source_name | varchar(255) | 文档名（去掉扩展名和版本号） |
| filename | varchar(512) | 原始文件名 |
| file_path | text | 落盘路径 |
| file_hash | varchar(64) | SHA-256，用于去重 |
| version | varchar(32) | 版本号，默认 v1.0 |
| status | varchar(32) | processing / active / failed |
| uploader / dept | varchar(128) | 上传人 / 部门 |
| chunk_count | int | 切分出的 chunk 数 |
| error_msg | text | 失败原因 |
| meta | jsonb | 扩展字段 |
| created_at / updated_at | timestamptz | 时间戳 |

### document_versions 表

记录每次入库的版本快照：`doc_id`、`version`、`filename`、`file_path`、`chunk_ids`（jsonb 数组）、`status`、`created_at`。

### Chroma collection

collection 名 `enterprise_kb`，距离度量 `cosine`。每条记录：

- `ids` → `chunk_id`（`{doc_id}_C01`）
- `documents` → chunk 干净原文
- `embeddings` → 768 维向量
- `metadatas` → `{doc_id, source, chapter, version}`

---

## 调试脚本

```bash
# 单独启动一个 Worker 消费队列（不启 FastAPI）
python test_ingest.py

# 直接查看 Chroma 里指定 chunk 的内容
python test_query.py
```

前端测试页：仓库根目录 `知识库问答测试页.html`，浏览器直接打开，可切换「问答 / 仅检索」模式，支持配置 baseUrl、top_k、distance_threshold。

---

## 已知限制 / TODO

- `.docx` / `.pdf` 解析目前用 python-docx / pypdf，复杂排版（多栏、扫描件）效果有限，后续可接 Docling
- `pipeline.py` 中 `_read_file` 已废弃（改用 `parsers.parse_file`），可清理
- chunk 的 `version` 目前硬编码 `v1.0`，未从 PG 读取当前版本
- 上传接口的错误以 200 + `error` 字段返回，未使用 HTTP 状态码
- 建表用 `create_all`，生产环境应改用 Alembic 迁移
- CORS 当前 `allow_origins=["*"]`，上线需收窄
