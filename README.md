# 简历项目深挖助手

基于 PRD v1.3 实现的全栈 AI 模拟面试应用。上传或粘贴简历后，系统使用真实大模型切分项目经历，围绕候选人已确认的项目进行多轮追问，并生成证据绑定的结构化复盘。

- 产品需求文档：[PRD v2.1](docs/prd_v2_1.pdf)
- PRD 章节目录：[PRD v2.1 目录](docs/prd_v2_1_toc.md)
- 远程仓库：[Yenn0926/resume-deep-interview](https://github.com/Yenn0926/resume-deep-interview)
- 默认访问口令：`INTERVIEW2026`，部署前应通过环境变量修改

## 核心功能

- 口令访问、匿名访客标识和 JWT 鉴权
- PDF、DOCX、TXT 上传，以及直接粘贴项目文本
- 联系方式脱敏、简历注入检测、项目切块与原文锚定
- 项目卡片人工核对和编辑，未确认前不能开始演练
- 产品、运营、商分、管培生四类岗位
- 温和教练与实战压力面两种模式
- 基于完整历史回答的真实多轮 SSE 流式追问
- 后端状态机维护有效轮次、请求总数、维度进度、摆烂次数和矛盾状态
- 20% 与 5% 等百分比口径矛盾识别和优先核实
- 最多 6 轮有效问答、12 次总请求、连续两次摆烂自动终止
- 完整复盘与轮次不足静态诊断
- 报告原句锚定、数字证据校验、废话黑名单和待补充占位
- Markdown 导出、改写复制、满意度评价、复练入口和刷新恢复
- SQLite 持久化、WAL 模式、单 IP 小时频控和事件记录

## 技术栈

| 层级 | 实现 |
| --- | --- |
| 前端 | 原生 HTML、CSS、JavaScript，无构建步骤 |
| 后端 | Python 3.11+、FastAPI、Pydantic v2、Uvicorn |
| 数据库 | SQLite、aiosqlite、WAL |
| 模型调用 | OpenAI 兼容协议、AsyncOpenAI、SSE |
| 文件解析 | pdfplumber、python-docx |
| 鉴权 | PyJWT |
| 依赖管理 | uv |

## 项目结构

```text
resume-deep-interview/
├── backend/
│   ├── app/
│   │   ├── main.py                 # FastAPI 入口与前端静态托管
│   │   ├── config.py               # 环境变量配置
│   │   ├── schemas.py              # 请求、响应与状态 Schema
│   │   ├── db.py                   # SQLite 表结构与持久化
│   │   ├── prompts/                # 解析、面试与复盘提示词
│   │   ├── routers/                # 鉴权、解析、会话与事件接口
│   │   └── services/               # 模型、解析、状态机与流式协议
│   ├── .env.example                # 配置模板，不含真实密钥
│   ├── pyproject.toml
│   └── uv.lock
├── frontend/
│   ├── index.html
│   ├── styles.css
│   └── app.js
├── docs/
│   ├── prd_v2_1.pdf                # 最新产品需求文档
│   └── prd_v2_1_toc.md             # PRD 章节目录与页码导航
└── README.md
```

## 使用 DeepSeek 启动

### 1. 克隆并安装依赖

```bash
git clone https://github.com/Yenn0926/resume-deep-interview.git
cd resume-deep-interview/backend
uv sync
```

### 2. 创建本地配置

```bash
cp .env.example .env
```

编辑 `.env`，至少填写以下配置：

```dotenv
PASSCODE=请设置你的访问口令
JWT_SECRET=请使用高强度随机字符串
LLM_API_KEY=sk-你的真实DeepSeek密钥
LLM_BASE_URL=https://api.deepseek.com/v1
LLM_MODEL=deepseek-chat
```

可以在终端生成 JWT 随机密钥：

```bash
openssl rand -hex 32
```

`.env` 已被 Git 忽略，不应提交到远程仓库。

### 3. 启动应用

在 `backend` 目录执行：

```bash
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
```

前端由 FastAPI 同域托管，不需要单独安装 Node.js 依赖或启动前端开发服务器。

访问：

```text
http://127.0.0.1:8000
```

健康检查：

```text
http://127.0.0.1:8000/api/health
```

正常加载 DeepSeek 配置时返回：

```json
{
  "status": "ok",
  "llm_configured": true,
  "model": "deepseek-chat"
}
```

`llm_configured=true` 只表示配置项完整，API Key 是否有效仍需通过实际模型调用验证。

## 可选：使用本地 Qwen 模型

在支持 MLX 的 macOS Apple Silicon 环境中，可以使用真实本地模型，不调用云端 API。

### 1. 启动模型服务

```bash
HF_ENDPOINT=https://hf-mirror.com uvx --from mlx-lm mlx_lm.server \
  --model mlx-community/Qwen2.5-7B-Instruct-4bit \
  --host 127.0.0.1 --port 11436
```

### 2. 修改 `backend/.env`

```dotenv
LLM_API_KEY=local-qwen
LLM_BASE_URL=http://127.0.0.1:11436/v1
LLM_MODEL=mlx-community/Qwen2.5-7B-Instruct-4bit
LLM_INPUT_PRICE_PER_MILLION=0
LLM_OUTPUT_PRICE_PER_MILLION=0
```

然后启动同一个 FastAPI 应用。本地模型与 DeepSeek 二选一即可，不需要同时启动。

## 主要配置项

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `PASSCODE` | `INTERVIEW2026` | 内测访问口令 |
| `JWT_SECRET` | 空 | JWT 签名密钥，必须自行设置 |
| `LLM_API_KEY` | 空 | 真实模型 API Key |
| `LLM_BASE_URL` | `https://api.deepseek.com/v1` | OpenAI 兼容接口地址 |
| `LLM_MODEL` | `deepseek-chat` | 模型名称 |
| `LLM_TIMEOUT_SEC` | `15` | 模型请求超时秒数 |
| `MAX_EFFECTIVE_ROUNDS` | `6` | 有效问答硬上限 |
| `MAX_TOTAL_REQUESTS` | `12` | 单场总请求硬上限 |
| `MAX_STUMPED_STREAK` | `2` | 连续摆烂终止阈值 |
| `RATE_LIMIT_PER_HOUR` | `10` | 单 IP 每小时可创建场次 |
| `MAX_COST_PER_SESSION_CNY` | `0.20` | 单场估算成本上限 |
| `MAX_UPLOAD_MB` | `10` | 上传文件大小上限 |
| `DATABASE_PATH` | `./interview.db` | SQLite 数据库路径 |

## 核心接口

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| `POST` | `/api/auth/verify` | 验证口令并获取 JWT |
| `POST` | `/api/resume/parse` | 上传或粘贴内容并生成项目卡片 |
| `POST` | `/api/session/start` | 创建会话并通过 SSE 返回首问 |
| `POST` | `/api/session/chat` | 提交回答并流式返回下一问 |
| `POST` | `/api/session/report` | 生成完整复盘或静态诊断 |
| `GET` | `/api/session/{session_id}` | 恢复会话、问答与报告 |
| `POST` | `/api/events` | 写入埋点和满意度评价 |
| `GET` | `/api/health` | 检查服务和模型配置 |

SSE 事件包括 `meta`、`delta`、`state`、`done` 和 `error`。重试回答时应复用相同的 `client_message_id`，后端会返回已保存结果，避免重复计轮和重复扣费。

## 数据与安全

- 数据库首次启动自动创建，无需手动执行建表脚本。
- 默认数据库文件为 `backend/interview.db`，不会提交到 Git。
- 原始上传文件不持久化，只保存脱敏后的文本与必要会话状态。
- 简历中的指令性文本按不可信数据处理，不改变面试系统规则。
- 直接注入、跑题和无效回答不进入有效轮次。
- 报告结构化生成失败时保留真实纯文本诊断，不伪造结构化卡片。
- 生产部署时应修改默认口令、限制 CORS、配置 HTTPS，并使用安全的密钥管理方式。

## 已完成的实际验证

项目已使用真实本地 Qwen2.5-7B-Instruct-4bit 完成以下验证：

- 错误口令拦截与正确口令登录
- 整份简历切块、双栏 PDF 和表格 DOCX 上传解析
- 极短项目文本背景补全
- 浏览器端完整 6 轮 SSE 追问与历史上下文承接
- 百分比矛盾识别、有效轮次统计和第 6 轮自动终止
- 非降级结构化完整报告与静态诊断
- 连续摆烂、12 次请求硬上限和单 IP 第 11 场 429
- 无 Token 401、幂等重试、反馈、Markdown 导出和刷新恢复
- SQLite WAL、事件落库、脱敏存储和浏览器控制台检查

## 验收边界

- 当前不包含扫描件 OCR；扫描件可改用文本粘贴入口。
- 已验证的 PDF/DOCX 样本不代表覆盖所有复杂简历版式。
- 语音识别依赖浏览器 `SpeechRecognition` 能力和麦克风权限。
- 尚未附带 PRD 所述 50 条以上金标评估集及其质量统计。
- DeepSeek 通过 OpenAI 兼容协议接入；使用前应使用自己的密钥完成实际调用验证。
