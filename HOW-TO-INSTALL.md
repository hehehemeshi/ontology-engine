# HOW-TO-INSTALL: ontology-engine v0.3.0

Hướng dẫn cài đặt, khởi tạo kho dữ liệu và cắm MCP vào AI. Bản HTML dễ đọc hơn: `HOW-TO-INSTALL.html`.

Trong tài liệu này, `<ROOT>` là thư mục bạn giải nén, ví dụ `D:/tools/ontology-engine-v0.3.0`.

Tài liệu dùng PowerShell trên Windows và Python 3.11+ đã có sẵn. Giải nén `dist/ontology-engine-v0.3.0.zip`: thư mục bên trong có `bin/ontology-engine.pyz`, `src`, `docs`, `skills` và hướng dẫn này. ZIP không chứa workspace hay model cá nhân.

Nếu chạy trong checkout mã nguồn, file chạy là `dist/ontology-engine.pyz`; `bin/ontology-engine.pyz` chỉ có trong bản ZIP đã giải nén.

---

## 0. Quy tắc quan trọng nhất: luôn cố định thư mục dữ liệu

Kho dữ liệu nằm ở `<ROOT>/.local/workspaces/<ten_du_an>/store.sqlite3`.
Nếu không cố định, mỗi lần chạy từ một thư mục khác nhau AI có thể thấy danh sách workspace rỗng.

Có 2 cách, chọn 1:

- **Cách 1 (cho lệnh CLI):** thêm `--local-dir "<ROOT>/.local"` ngay sau tên chương trình.
- **Cách 2 (cho MCP và mọi lệnh):** đặt biến môi trường `ONTOLOGY_ENGINE_LOCAL_DIR=<ROOT>/.local`.

PowerShell, đặt cho phiên hiện tại:

```powershell
$env:ONTOLOGY_ENGINE_LOCAL_DIR = "D:/tools/ontology-engine-v0.3.0/.local"
```

---

## 1. Chọn chế độ cài đặt

### Chế độ A: chạy ngay, không cài gì (khuyến nghị cho máy công ty chặn mạng hoặc không có quyền Admin)

Chỉ cần Python 3.11 trở lên. Kiểm tra:

```powershell
python --version
```

Chạy thử:

```powershell
$Root = "D:/tools/ontology-engine-v0.3.0"
$Python = (Get-Command python -ErrorAction Stop).Source
$ONT = Join-Path $Root "bin/ontology-engine.pyz"
$env:ONTOLOGY_ENGINE_LOCAL_DIR = Join-Path $Root ".local"
& $Python -B $ONT workspaces
```

Chế độ A đọc được `.xlsx`, `.xlsm`, `.csv`, `.tsv`, `.json`, `.jsonl`, `.sqlite`. Có đầy đủ tìm kiếm từ khóa (BM25), chẩn đoán xAI và MCP Server 9 tool.

Lần đầu, `{"ok": true, "workspaces": []}` là bình thường. Giữ các biến trong cùng phiên PowerShell. Nếu dùng checkout, đặt `$Root` thành thư mục checkout và `$ONT = Join-Path $Root "dist/ontology-engine.pyz"`.

### Chế độ B: dùng môi trường đã chuẩn bị offline (tùy chọn)

Chỉ cần khi đọc `.parquet` (`pyarrow>=26.0.1`) hoặc tìm kiếm vector (`sentence-transformers>=6.3.0` và model local). Hai thư viện khai báo này còn có phụ thuộc bắc cầu. Theo quy tắc dự án, không tải model hoặc cài package mới trong quy trình này; dùng môi trường đã được IT chuẩn bị.

```powershell
$Python = "D:/tools/ontology-env/Scripts/python.exe"
& $Python -B -c "import pyarrow, sentence_transformers; print('Optional imports OK')"
$env:HF_HUB_OFFLINE = "1"
$env:TRANSFORMERS_OFFLINE = "1"
$env:ONTOLOGY_ENGINE_MODEL_CACHE = "D:/models/granite-embedding"
```

Dùng chính `$Python` này cho CLI và trường `command` của MCP. Không cần activate hay đổi Execution Policy. Model cần đủ cấu hình, tokenizer và trọng số `.safetensors`, không phải chỉ một file trọng số. Bộ kiểm tra từ chối `.py`, `.bin`, `.pt`, `.pkl`, `.pickle` và các cấu hình yêu cầu mã tùy biến.

Không có thư viện/model phù hợp thì tìm kiếm quay về lexical. Đọc Parquet vẫn cần pyarrow; thiếu thì dùng CSV hoặc môi trường đã chuẩn bị. Chế độ A có thể chạy `-I -B` để kiểm tra bằng thư viện chuẩn; tránh `-I` khi cần package ở user site-packages.

---

## 2. Khởi tạo kho dữ liệu lần đầu (5 bước)

Tiếp tục dùng `$Root`, `$Python`, `$ONT` từ mục 1 trong cùng phiên PowerShell. Tên workspace gồm chữ thường ASCII, số, `_`, `-`, dài 1–64 ký tự và bắt đầu bằng chữ hoặc số.

```powershell
$WorkDir = Join-Path $env:ONTOLOGY_ENGINE_LOCAL_DIR "workspaces/ten_du_an"
$Ontology = Join-Path $WorkDir "ontology.yaml"
$Report = Join-Path $WorkDir "xai_report.html"
```

**Bước 1. Xuất dữ liệu chỉ đọc từ SQL Server.**
Dùng `docs/sql/sqlserver_readonly_extract_kit.sql`, hướng dẫn chi tiết ở `docs/DATA_EXTRACTION_GUIDE.md`.
Nếu đã có CSV/Excel/SQLite, bỏ qua bước xuất SQL Server. Engine đọc bản xuất, không kết nối trực tiếp SQL Server; SQL trong priors chỉ được phân tích tĩnh, không được thực thi.
Bạn sẽ có: thư mục dữ liệu mẫu (`samples/*.csv`), file metadata (`prior_schema_metadata.csv`), file SQL của View và Procedure (`prior_views_and_procs.sql`).

**Bước 2. Nạp dữ liệu mẫu và thiết kế cũ.**

```powershell
& $Python -B $ONT ingest ten_du_an "D:/data/samples"
& $Python -B $ONT ingest-priors ten_du_an "D:/data/priors"
```

**Bước 3. Phân tích và xem báo cáo xAI.**

```powershell
& $Python -B $ONT profile ten_du_an
& $Python -B $ONT explain ten_du_an --html $Report
```

Mở `xai_report.html` bằng trình duyệt. Các mối nối được chia 3 nhóm: Selected (đã chọn), Needs Repair (cần sửa, kèm câu SQL gợi ý), Rejected (bị loại, kèm lý do).

File báo cáo ở `$Report`. Giữ mọi báo cáo, YAML và dữ liệu sinh ra trong `$Root/.local`; không dùng symlink/junction hay đường dẫn `..`. Bỏ qua `ingest-priors` nếu chưa có thiết kế cũ. SQL gợi ý sửa join cần được người dùng kiểm tra, không tự chạy trên nguồn.

**Bước 4. Sinh ontology, duyệt, biên dịch.**

```powershell
& $Python -B $ONT scaffold ten_du_an $Ontology
```

Mở file YAML, đổi `status: draft` thành `status: certified` ở các mục bạn đã kiểm tra. Thêm KPI chuẩn vào mục `metrics` nếu có. Sau đó:

```powershell
& $Python -B $ONT compile ten_du_an $Ontology
& $Python -B $ONT embed ten_du_an
```

`embed` là tùy chọn. Nếu không có model offline nó báo `lexical_only: true`, không phải lỗi.

**Bước 5. Xác nhận sẵn sàng.**

```powershell
& $Python -B $ONT workspaces
```

Kết quả phải có `ready_for_queries: true` cho `ten_du_an`.

Cờ này chỉ xác nhận đã có bảng và term biên dịch; không chứng nhận tính đúng nghiệp vụ. Chỉ đổi từng mục sang `certified` sau khi người dùng kiểm tra. Sau mỗi lệnh, kiểm tra `$LASTEXITCODE` bằng `0` và JSON có `ok: true`; dừng xử lý nếu có lỗi.

---

## 3. Cắm MCP Server vào công cụ AI

Thay `D:/tools/ontology-engine-v0.3.0` bằng đường dẫn thật của bạn. Dùng đường dẫn đầy đủ tới `python.exe` nếu máy không nhận lệnh `python`.

MCP phải dùng cùng Python và cùng `.local` với CLI. Biến môi trường trong PowerShell chỉ tồn tại ở phiên hiện tại, không tự truyền vào ứng dụng đã mở. Nếu dùng embedding, thêm `HF_HUB_OFFLINE`, `TRANSFORMERS_OFFLINE` (giá trị `"1"`) và `ONTOLOGY_ENGINE_MODEL_CACHE` vào `env` của MCP. Giữ nguyên cấu hình các server khác.

### Claude Code

```powershell
claude mcp add ontology-engine -e ONTOLOGY_ENGINE_LOCAL_DIR=D:/tools/ontology-engine-v0.3.0/.local -- python -B D:/tools/ontology-engine-v0.3.0/bin/ontology-engine.pyz serve-mcp
```

Hoặc file `.mcp.json`:

```json
{
  "mcpServers": {
    "ontology-engine": {
      "command": "python",
      "args": ["-B", "D:/tools/ontology-engine-v0.3.0/bin/ontology-engine.pyz", "serve-mcp"],
      "env": { "ONTOLOGY_ENGINE_LOCAL_DIR": "D:/tools/ontology-engine-v0.3.0/.local" }
    }
  }
}
```

### Antigravity (agy), Cursor, Windsurf

Thêm vào file cấu hình MCP của công cụ (`mcp_config.json` hoặc `.cursor/mcp.json`), cùng nội dung JSON như trên.

### Codex CLI

Thêm vào `~/.codex/config.toml`:

```toml
[mcp_servers.ontology_engine]
command = "python"
args = ["-B", "D:/tools/ontology-engine-v0.3.0/bin/ontology-engine.pyz", "serve-mcp"]

[mcp_servers.ontology_engine.env]
ONTOLOGY_ENGINE_LOCAL_DIR = "D:/tools/ontology-engine-v0.3.0/.local"
```

### Cài 2 Agent Skill đi kèm

Chép 2 thư mục sau vào nơi lưu skill của công cụ AI bạn dùng:

Chép cả thư mục chứa `SKILL.md`, giữ nguyên tên thư mục. MCP vẫn chạy khi chưa cài skill.

- `skills/ontology-builder/SKILL.md` (quy trình xây ontology)
- `skills/ontology-analyst/SKILL.md` (kỷ luật tra cứu trước khi viết SQL)

Sau khi cấu hình, khởi động lại công cụ AI. AI sẽ thấy 9 tool chỉ đọc: `list_workspaces`, `check_answerable`, `search_ontology`, `get_term`, `find_join_path`, `get_metric`, `explain_relationships`, `validate_sql`, `run_sql`.

---

## 4. Kiểm tra sau cài đặt và xử lý lỗi

Câu prompt đầu tiên để thử:

> Liệt kê các workspace trong ontology-engine, kiểm tra các bảng hiện có và giải thích mối quan hệ giữa chúng.

| Triệu chứng | Nguyên nhân thường gặp | Cách xử lý |
| :--- | :--- | :--- |
| AI báo `workspaces: []` rỗng | Chạy ở thư mục dữ liệu khác với lúc nạp | Đặt đúng `ONTOLOGY_ENGINE_LOCAL_DIR` trong cấu hình MCP, trùng với thư mục đã dùng khi `ingest` |
| `python` không được nhận diện | Python chưa vào PATH | Thay `python` bằng đường dẫn đầy đủ tới `python.exe`, ví dụ `C:/Python313/python.exe` |
| `.parquet` báo cần `pyarrow` | Đang dùng Chế độ A | Cài Chế độ B hoặc đổi file sang CSV |
| `blocked_reason: unretrieved_tables` | AI chưa tra cứu bảng trước khi viết SQL | Bình thường. AI gọi `get_term` hoặc `find_join_path` rồi thử lại |
| `blocked_reason: fanout_warning` | Câu SQL có nguy cơ nhân đôi dòng | Bình thường. Gom nhóm bằng CTE trước khi nối, đừng bật `allow_warnings` bừa bãi |
| `blocked_reason: empty_result_probe` | Điều kiện lọc trả 0 dòng | Xem `filter_probes` để biết giá trị thật trong cột (đúng chữ hoa/thường) |

---

### Kiểm tra nhanh bằng dữ liệu mẫu, không cần SQL Server

Chạy trong phiên đã đặt `$Root`, `$Python`, `$ONT`. Bộ mẫu dùng thư mục riêng, không đụng dữ liệu nghiệp vụ. Nếu thư mục đã có, lệnh dừng để tránh ghi đè.

```powershell
$Check = Join-Path $Root ".local/install-check"
if (Test-Path $Check) { throw "install-check already exists; choose a new folder" }
$Samples = Join-Path $Check "samples"
New-Item -ItemType Directory -Path $Samples -Force | Out-Null
Set-Content -Encoding ascii -LiteralPath "$Samples/customers.csv" -Value "id,name`n1,Alice`n2,Bob"
Set-Content -Encoding ascii -LiteralPath "$Samples/orders.csv" -Value "order_id,customer_id,amount`n10,1,120.5`n11,2,80.0"
$Before = Get-ChildItem $Samples -File | Get-FileHash -Algorithm SHA256
$CheckLocal = Join-Path $Check "store"
$CheckYaml = Join-Path $Check "ontology.yaml"
& $Python -B $ONT --local-dir $CheckLocal ingest install_demo $Samples
& $Python -B $ONT --local-dir $CheckLocal profile install_demo
& $Python -B $ONT --local-dir $CheckLocal scaffold install_demo $CheckYaml
& $Python -B $ONT --local-dir $CheckLocal compile install_demo $CheckYaml
& $Python -B $ONT --local-dir $CheckLocal workspaces
& $Python -B $ONT --local-dir $CheckLocal search install_demo orders
& $Python -B $ONT --local-dir $CheckLocal sql install_demo "SELECT SUM(amount) AS total FROM orders" --retrieved-tables orders
$After = Get-ChildItem $Samples -File | Get-FileHash -Algorithm SHA256
Compare-Object $Before $After -Property Path,Hash
```

Mong đợi: mỗi lệnh CLI thành công, `install_demo` sẵn sàng, tìm thấy `orders`, tổng `200.5`, và `Compare-Object` không có dòng khác biệt. Ontology mẫu vẫn là draft nên kết quả có thể kèm cảnh báo draft. `--local-dir` ưu tiên hơn biến môi trường; bộ mẫu không xuất hiện trong MCP nghiệp vụ vì dùng kho riêng.

### Sao lưu và cập nhật

Dừng MCP và CLI trước khi sao lưu toàn bộ `.local` vào nơi được phép lưu dữ liệu. Giữ cả SQLite, YAML đã duyệt và model/cache cần thiết. ZIP chỉ chứa phần mềm, không phải bản sao lưu dữ liệu. Khi cập nhật, giữ đường dẫn dữ liệu đã cố định rồi kiểm tra lại `workspaces`, tìm kiếm và câu SQL đối soát.

---

## 5. Tài liệu đi kèm

- `docs/CONCEPT_OVERVIEW.html`: khái niệm tầng ontology.
- `docs/PLAN_V03.html`: nghiệp vụ, thuật toán 4 giai đoạn, đường đi 3 luồng.
- `docs/BENCHMARK_RESULTS_V03.html`: kết quả đối chứng B0, v0.2, v0.3.
- `docs/SAMPLE_XAI_REPORT.html`: báo cáo xAI mẫu.
- `docs/IMPLEMENTATION_SPEC.html`: đặc tả kỹ thuật.
- `docs/PACKAGE_SECURITY_REPORT.md`: báo cáo an toàn thư viện.
- `docs/DATA_EXTRACTION_GUIDE.md` và `docs/sql/sqlserver_readonly_extract_kit.sql`: trích xuất chỉ đọc từ SQL Server.
