# 📱 Hướng dẫn xây dựng hệ thống TikTok tự động — làm hoàn toàn trên iPad

Tài liệu này dành cho người mới bắt đầu. Bạn chỉ cần **iPad + Safari + vài ứng dụng miễn phí**, không cần laptop.
Làm lần lượt từ Bước 1 đến Bước 10. Tổng thời gian lần đầu: khoảng **1,5–2 giờ**.

---

## 0. Hệ thống làm gì?

```mermaid
flowchart TD
    A["06:30 mỗi ngày<br/>n8n kiểm tra kế hoạch"] -->|hết kế hoạch| B["Quét kênh đối thủ (Apify)<br/>Claude lập kế hoạch 30 ngày<br/>+ gia đình nhân vật cố định"]
    B --> C["📲 Telegram: bạn duyệt kế hoạch"]
    D["07:00 mỗi ngày"] --> E["Claude viết kịch bản 4 cảnh × 8 giây"]
    C --> E
    E --> F["📲 Telegram: Duyệt / Viết lại / Góp ý"]
    F -->|Duyệt| G["Bot gửi 4 prompt clip"]
    G --> H["Bạn tạo 4 clip MIỄN PHÍ trên Google Flow<br/>(~5 phút trên iPad) rồi gửi lại bot"]
    G -.->|tuỳ chọn, trả phí, phải duyệt ngân sách| H2["Gemini API tạo clip tự động"]
    H --> I["Worker ghép video 24–32 giây:<br/>4 clip + giọng đọc AI + phụ đề"]
    H2 --> I
    I --> J["📲 Telegram: Duyệt video"]
    J -->|Duyệt| K["Đăng lên các kênh TikTok của bạn"]
```

**Ba thành phần chạy trên 1 máy chủ ảo (VPS):**

| Thành phần | Vai trò |
|---|---|
| **n8n** | "Bộ não điều phối": hẹn giờ mỗi ngày, nhận/gửi tin Telegram, gọi các bước. Bạn xem được mọi lần chạy trên giao diện web. |
| **worker** (Python, có sẵn trong dự án) | Gọi Claude viết kế hoạch/kịch bản, kiểm soát ngân sách, nhận clip, ghép video bằng FFmpeg, giọng đọc edge-tts, đăng TikTok. |
| **Caddy** | Tạo HTTPS miễn phí để Telegram và TikTok gửi dữ liệu về được. |

### Chi phí — điều quan trọng cần biết trước

| Hạng mục | Chi phí | Ghi chú |
|---|---|---|
| Google Flow (tạo clip AI 8 giây) | **$0** | Có lượt miễn phí mỗi ngày, đủ khoảng 4 clip. **Không có API miễn phí** nên bước này bạn bấm tay ~5 phút/ngày. Tự động hoá trang web Flow vi phạm điều khoản Google, dễ bị khoá tài khoản nên hệ thống không làm. |
| Giọng đọc chủ đề 1, 2 (edge-tts), ghép video (FFmpeg), phụ đề, n8n, Telegram | **$0** | |
| Giọng đọc chủ đề 3 (Google Cloud Text-to-Speech, Chirp 3 HD) | **$0** tới 1 triệu ký tự/tháng (≈ 1.000 video) | Cần bật thanh toán và khoá API (mục 3.4); vượt mức $30 / 1 triệu ký tự. |
| Apify (quét đối thủ) | **$0** | Gói Free tặng ~5 USD/tháng, đủ dùng. |
| **Claude API** | **~2–5 USD/tháng** | **Bắt buộc** — không có gói miễn phí. Phải nạp tối thiểu 5 USD. Bot sẽ **xin bạn duyệt** trước khi dùng. |
| **VPS** | $0 (Oracle Free) hoặc ~4–6 USD/tháng | Xem Bước 4. |
| Gemini API (clip tự động) | ~0,19 USD/clip → ~0,8 USD/video | **Tuỳ chọn.** Chỉ chạy khi bạn bấm và duyệt ngân sách. |

**Cơ chế duyệt ngân sách:** mọi dịch vụ trả phí đều có hạn mức tháng (`budget` trong `config.yaml`). Khi sắp vượt,
bot gửi tin "💰 Yêu cầu duyệt ngân sách" kèm số tiền và lý do. **Chưa bấm ✅ Duyệt thì hệ thống không tiêu đồng nào.**
Gõ `/ngansach` bất kỳ lúc nào để xem đã tiêu bao nhiêu.

---

## Bước 1. Cài ứng dụng trên iPad (5 phút)

Mở **App Store**, cài:

1. **Telegram** — nơi bạn duyệt kịch bản, gửi clip, duyệt video.
2. **Termius** (miễn phí) — để gõ lệnh vào VPS (SSH).
3. *(Tuỳ chọn)* **Claude** — để hỏi khi gặp lỗi; và dùng **Claude Code trên web** (claude.ai/code) để sửa dự án (Bước 10).

Bạn cũng cần: 1 tài khoản Google (cho Google Flow), 1 thẻ Visa/Mastercard (nạp Claude API; VPS Oracle cũng cần thẻ để xác minh).

---

## Bước 2. Tạo bot Telegram (5 phút)

1. Mở Telegram, tìm **@BotFather** (có dấu tích xanh) → bấm **Start**.
2. Gõ `/newbot` → đặt tên hiển thị (vd `Trợ lý Tuổi Thơ`) → đặt username kết thúc bằng `bot` (vd `tuoitho8x9x_bot`).
3. BotFather trả về **token** dạng `7123456789:AAH...`. Chạm giữ → **Sao chép** → dán tạm vào app **Ghi chú**.
   ⚠️ Token như mật khẩu — không gửi cho ai.

> Nếu bạn từng chạy bot Python cũ của dự án: dùng **chính token cũ** được, script cài đặt sẽ tự tắt bot cũ.

---

## Bước 3. Lấy các khoá API (15 phút)

### 3.1 Claude API (bắt buộc)
1. Safari → **console.anthropic.com** → đăng ký/đăng nhập.
2. **Settings → Billing** → nạp **5 USD** (tối thiểu).
3. **API Keys → Create Key** → đặt tên `tiktok-agent` → sao chép khoá `sk-ant-...` vào Ghi chú.
4. *(Khuyên dùng)* **Settings → Limits** → đặt giới hạn chi tiêu tháng (vd 10 USD) — lớp bảo vệ thứ hai ngoài cơ chế duyệt của bot.

### 3.2 Apify (nên có, miễn phí)
1. **console.apify.com** → đăng ký gói **Free**.
2. **Settings → API & Integrations** → sao chép **Personal API token**.

### 3.3 Pixabay (tuỳ chọn, miễn phí) — video dự phòng khi thiếu clip
**pixabay.com/api/docs** → đăng nhập → kéo xuống phần *Parameters*, khoá nằm ở dòng `key`.

### 3.4 Giọng Google — giọng đọc chủ đề 3 "Những lời răn dạy" (cần cho chủ đề 3; 1 triệu ký tự/tháng miễn phí)
Chủ đề 3 đọc bằng **Google Cloud Text-to-Speech, giọng Chirp 3 HD** (chủ đề 1, 2 vẫn dùng giọng Microsoft miễn phí).
Một video 60 giây ≈ 1.000 ký tự, nên 1 triệu ký tự miễn phí mỗi tháng ≈ 1.000 video; vượt mức thì $30 / 1 triệu ký tự.
1. Vào **console.cloud.google.com** → đăng nhập Gmail → ô chọn dự án trên cùng → **New project** → đặt tên (vd
   `tiktok-giong`) → **Create**, rồi chọn đúng dự án đó.
2. **Bật thanh toán:** menu ☰ → **Billing** → **Link a billing account** → thêm thẻ. Google bắt buộc bước này kể cả khi
   chỉ dùng phần miễn phí. Nên vào **Billing → Budgets & alerts** tạo ngân sách 1 USD để nhận email cảnh báo.
3. **Bật API:** ô tìm kiếm trên cùng → gõ `Cloud Text-to-Speech API` → **Enable**.
4. **Tạo khoá:** menu ☰ → **APIs & Services → Credentials** → **+ Create credentials → API key** → chép khoá
   (bắt đầu bằng `AIza…`). Bấm **Edit API key** → **API restrictions → Restrict key** → chỉ chọn
   **Cloud Text-to-Speech API** → **Save** (lộ khoá cũng chỉ dùng được cho đọc giọng).
5. Lúc cài ở Bước 6, dán khoá khi được hỏi *Google Cloud Text-to-Speech API key*. Đã cài rồi thì trong Termius chạy
   lệnh cập nhật, khi được hỏi khoá thì dán vào:
   ```bash
   curl -fsSL https://raw.githubusercontent.com/sinhtd1503-png/Claude--code-lab/main/deploy/install.sh | bash
   ```
   (Hoặc tự sửa: `cd /opt/tiktok-agent && nano .env` → dòng `GOOGLE_TTS_API_KEY=AIza…`, không dấu cách → Ctrl+O,
   Enter, Ctrl+X → `bash deploy/install.sh`.)
6. Kiểm tra: gõ `/giongdoc` → bấm **🔊 Nghe thử khuôn đọc**. Dòng *☁️ Google TTS tháng này* cho biết đã dùng bao nhiêu
   ký tự. Nếu Google từ chối, bot báo rõ lý do (khoá sai / chưa bật thanh toán / chưa bật API / khoá bị giới hạn) kèm
   nút **🔄 Thử lại** — sửa xong bấm là bot đọc tiếp, phần đã đọc được giữ lại. Google trục trặc tạm thời thì bot tự
   chờ rồi thử lại (tới ~4 phút) trước khi báo.

> Khoá TikTok làm ở Bước 8 (cần tên miền của VPS trước).

---

## Bước 4. Thuê VPS (20–30 phút)

Cần: **Ubuntu 24.04** (hoặc 22.04), **≥ 2 GB RAM**, **≥ 30 GB ổ đĩa**. Chọn **một** trong hai cách:

### Cách A — Oracle Cloud Always Free ($0, khó hơn một chút)
1. Safari → **oracle.com/cloud/free** → đăng ký (cần thẻ để xác minh; theo chính sách hiện tại gói Always Free không trừ tiền, chính sách có thể thay đổi).
2. Menu ☰ → **Compute → Instances → Create instance**:
   - **Image:** Canonical Ubuntu 24.04
   - **Shape:** *Ampere* `VM.Standard.A1.Flex` — 2 OCPU, 12 GB RAM (nằm trong hạn mức miễn phí). Nếu báo hết chỗ ("Out of capacity"), thử lại sau vài giờ hoặc chọn vùng khác.
   - **Add SSH keys:** chọn **Generate a key pair for me** → bấm **Save private key** (file `.key` lưu vào app **Tệp**).
   - Bấm **Create**. Đợi trạng thái **Running**, ghi lại **Public IP address**.
3. **Mở cổng 80 và 443** (bắt buộc với Oracle): trên trang instance → mục **Primary VNIC** → bấm vào **Subnet** → **Security Lists** → **Default Security List** → **Add Ingress Rules**:
   - Source CIDR `0.0.0.0/0`, IP Protocol `TCP`, Destination Port Range `80,443` → **Add**.
   (Phần tường lửa bên trong máy, script cài đặt tự mở.)
4. Tên đăng nhập SSH: `ubuntu`.

### Cách B — VPS trả phí ~4–6 USD/tháng (dễ nhất)
Ví dụ Hetzner (CX22), Vultr, DigitalOcean. Tạo máy **Ubuntu 24.04**, 2 GB RAM trở lên, chọn đăng nhập bằng **mật khẩu root** (dễ nhất trên iPad).
Ghi lại **IP** và **mật khẩu**. Tên đăng nhập: `root`.

> Đây là chi phí bạn tự chọn trả trực tiếp cho nhà cung cấp; bot không quản lý khoản này.

---

## Bước 5. Kết nối vào VPS bằng Termius (10 phút)

1. Mở **Termius** → **Hosts** → **+** → **New Host**:
   - **Hostname:** IP của VPS
   - **Username:** `ubuntu` (Oracle) hoặc `root` (VPS khác)
   - **Password** (Cách B) — hoặc **Key** (Cách A): bấm **Keys → +** → **Import from file** → chọn file `.key` đã lưu.
2. Bấm vào host vừa tạo để kết nối → chọn **Continue/Trust** khi hỏi về fingerprint.
3. Thấy dấu nhắc lệnh như `ubuntu@...:~$` là thành công.

> Không dùng được Termius? Oracle có **Cloud Shell** / **Console connection** ngay trong Safari; Hetzner/Vultr có nút **Console** trên web.

**Mẹo gõ lệnh trên iPad:** sao chép lệnh trong hướng dẫn này (chạm giữ → Sao chép) rồi chạm giữ trong Termius → **Paste**.

---

## Bước 6. Cài toàn bộ hệ thống bằng 1 lệnh (10–15 phút)

Trong Termius, dán **lần lượt** 2 lệnh:

```bash
sudo -i
```

```bash
curl -fsSL https://raw.githubusercontent.com/sinhtd1503-png/Claude--code-lab/main/deploy/install.sh | bash
```

Script sẽ hỏi từng khoá — dán các giá trị đã lưu ở Bước 2–3 rồi **Enter** (khoá tuỳ chọn có thể Enter để bỏ qua):

```
  Token bot Telegram (từ @BotFather): 7123456789:AAH...
  Claude API key (console.anthropic.com, bắt đầu bằng sk-ant-): sk-ant-...
  Apify token (quét đối thủ) (Enter để bỏ qua): apify_api_...
  TikTok Client Key (Enter để bỏ qua):            ← Enter (làm ở Bước 8)
  ...
```

Script tự làm: cài Docker, tải code về `/opt/tiktok-agent`, tạo mật khẩu nội bộ, tạo tên miền miễn phí
dạng `158-101-1-2.sslip.io` trỏ về VPS, xin chứng chỉ HTTPS, nạp workflow vào n8n, đăng ký webhook Telegram.
Cuối cùng in ra:

```
✅ XONG!
   • Giao diện n8n:  https://158-101-1-2.sslip.io
   • Mở Telegram, gửi /start cho bot → bot trả lời Chat ID.
```

---

## Bước 7. Khoá bot chỉ cho riêng bạn + mở n8n (5 phút)

1. Telegram → mở bot của bạn → gửi `/start`. Bot trả lời: **Chat ID của bạn là `123456789`**.
2. Quay lại Termius, gõ:
   ```bash
   cd /opt/tiktok-agent && nano .env
   ```
   Dùng phím mũi tên tìm dòng `TELEGRAM_CHAT_ID=` → gõ số Chat ID vào sau dấu `=`.
   Lưu: **Ctrl + O**, **Enter**, thoát: **Ctrl + X**. (Bàn phím iPad: Termius có thanh phím Ctrl phía trên bàn phím ảo.)
3. Chạy lại lệnh cài để áp dụng (nhanh hơn lần đầu):
   ```bash
   bash deploy/install.sh
   ```
4. Từ giờ bot **chỉ nhận lệnh từ bạn**. Gửi `/start` → bot hiện danh sách lệnh.
5. Safari → mở địa chỉ n8n đã in ra → tạo tài khoản quản trị (email + mật khẩu mạnh). Bạn sẽ thấy workflow
   **"TikTok Agent – Telegram duyệt bài"** đang bật (Active). Không cần sửa gì. Tab **Executions** cho xem lịch sử từng lần chạy.

---

## Bước 8. Kết nối TikTok để tự động đăng (20–30 phút)

1. Safari → **developers.tiktok.com** → đăng nhập → **Manage apps → Connect an app** (tạo app).
2. Điền thông tin app. Phần **Terms of Service URL** và **Privacy Policy URL** dùng trang có sẵn của dự án:
   `https://sinhtd1503-png.github.io/Claude--code-lab/`
3. **Add products:** thêm **Login Kit** và **Content Posting API**.
4. **Login Kit → Redirect URI:** dán `https://<tên-miền-của-bạn>/tiktok/callback`
   (đúng địa chỉ script in ra ở dòng "Link kết nối TikTok").
5. **Scopes:** bật `user.info.basic`, `video.upload`, `video.publish`.
6. Khi app chưa được TikTok duyệt, vào **Sandbox** → thêm **Target users** là các tài khoản TikTok của bạn.
7. Sao chép **Client key** và **Client secret** → Termius:
   ```bash
   cd /opt/tiktok-agent && nano .env      # điền TIKTOK_CLIENT_KEY= và TIKTOK_CLIENT_SECRET=
   bash deploy/install.sh
   ```
8. **Nhiều kênh TikTok:** sửa danh sách kênh (đặt tên không dấu, không cách):
   ```bash
   nano config.yaml        # tìm mục accounts:, vd:  - "kenh_chinh"   - "kenh_phu"
   docker compose restart worker
   ```
9. Telegram → gửi `/tiktok` → bot gửi link cho từng kênh. Mở link bằng Safari, **đăng nhập đúng tài khoản** → **Cho phép**.
   Trang báo "✅ Đã kết nối". Kết nối kênh tiếp theo: đăng xuất TikTok trên Safari rồi mở link kế tiếp.
   Gõ `/trangthai` để kiểm tra (✅ = đã kết nối).

**Lưu ý về chính sách TikTok:**
- Mặc định `post_mode: "inbox"`: video được đẩy vào **hộp nháp** trong app TikTok; bạn mở app, dán caption bot gửi, bấm Đăng (10 giây/video). Cách này dùng được ngay.
- `post_mode: "direct"` (đăng thẳng): chỉ đăng **công khai** được sau khi app qua **audit** của TikTok; trước đó video chỉ ở chế độ riêng tư.
- Đăng **cùng một video** lên nhiều kênh có thể bị TikTok giảm phân phối — cân nhắc.

---

## Bước 8b. Tự lưu kịch bản đã duyệt lên Google Drive (15 phút, miễn phí)

Mỗi lần bạn bấm **Duyệt kịch bản**, hệ thống cập nhật một file Google Docs **"Kịch bản đã duyệt – TikTok Agent"**
(trong thư mục **TikTok Agent** trên Drive), chứa toàn bộ kịch bản đã duyệt kèm thoại từng cảnh, nhạc, caption; mới nhất ở trên.
Ứng dụng chỉ thấy thư mục và file do nó tạo, không đọc được file khác trên Drive của bạn.

1. Safari → **console.cloud.google.com** → đăng nhập Gmail → chọn **Select a project → New project** → tên `TikTok Agent` → **Create**.
2. Ô tìm kiếm trên cùng gõ **Google Drive API** → bấm vào → **Enable**.
3. Menu ☰ → **APIs & Services → OAuth consent screen** (hoặc **Google Auth Platform**) → **Get started**:
   App name `TikTok Agent`, email của bạn → Audience **External** → điền email liên hệ → **Create**.
4. Mục **Audience** → bấm **Publish app** → **Confirm** (trạng thái **In production**).
   ⚠️ Nếu để "Testing", Google tự huỷ quyền sau 7 ngày. App chỉ xin quyền `drive.file` nên không cần Google xét duyệt.
5. Mục **Clients** (hoặc **Credentials → Create credentials → OAuth client ID**) → Application type
   **TVs and Limited Input devices** → tên `tiktok-agent` → **Create** → chép **Client ID** và **Client secret** vào Ghi chú.
6. Termius chạy lệnh cập nhật; khi được hỏi **Google OAuth Client ID / Secret** thì dán vào:
   ```bash
   curl -fsSL https://raw.githubusercontent.com/sinhtd1503-png/Claude--code-lab/main/deploy/install.sh | UPDATE_WORKFLOW=1 bash
   ```
7. Telegram gửi `/drive` → bot gửi **mã** → Safari mở **google.com/device**, nhập mã → chọn tài khoản → **Allow / Cho phép**
   (nếu Google cảnh báo "chưa xác minh" thì bấm **Advanced → Go to TikTok Agent**) → quay lại Telegram bấm **✅ Tôi đã cho phép**.
8. Bot báo **"Đã kết nối Google Drive"** kèm link file. Từ giờ mỗi lần duyệt kịch bản, tin xác nhận sẽ có dòng **📄 Đã lưu vào Google Drive**.

---

## Bước 9. Chạy thử lần đầu (30 phút)

1. Telegram → gửi `/kehoach`.
2. Bot gửi **💰 Yêu cầu duyệt ngân sách** cho Claude (~5 USD/tháng) → bấm **✅ Duyệt**.
3. 2–5 phút sau bot gửi **🗓 Kế hoạch 30 ngày**: gia đình nhân vật cố định + lịch 30 chủ đề.
   - Đồng ý → **✅ Duyệt kế hoạch**.
   - Muốn sửa → **Trả lời (Reply)** tin nhắn kế hoạch (chạm giữ tin → Trả lời) và gõ góp ý, vd "thêm chủ đề Tết, bớt chủ đề trường học".
4. **Cài 6 nhân vật cố định (làm 1 lần, dùng mãi):** gửi `/nhanvat` → bot gửi 6 thẻ: **Ông, Bà, Bố, Mẹ, bé trai
   (Cu Tí), bé gái (Bé Na)**, mỗi thẻ có ngoại hình, giọng, cách xưng hô. Mọi kịch bản và prompt clip dùng nguyên văn
   các thẻ này, nên mặt, quần áo và giọng giống nhau giữa các clip.
   - **Ảnh mẫu:** thẻ nào báo "Chưa có ảnh mẫu" thì chạm khung prompt (tự sao chép) → tạo ảnh trên Google Flow
     (chế độ ảnh) hoặc Gemini → lưu ảnh đẹp nhất → gửi ảnh vào bot, **chú thích là tên nhân vật** (vd `Ông`).
     Hoặc gửi ảnh của bạn (ảnh tự vẽ/AI, không dùng ảnh người thật khi chưa được đồng ý). Bot tự mô tả ngoại hình
     theo ảnh và lưu ảnh làm mẫu.
   - **Sửa mô tả:** **Trả lời** thẻ nhân vật, gõ từng dòng `Tên: …`, `Vai: …`, `Ngoại hình: …`, `Giọng: …`,
     `Cách nói: …`. Ngoại hình và Giọng nên viết tiếng Anh.
   - **Thay ảnh:** bấm **📷 Thay ảnh** dưới thẻ nhân vật rồi gửi ảnh mới (không cần chú thích).
   - **Thêm nhân vật** (hàng xóm, thầy cô…): gửi ảnh với chú thích `Tên - vai` → bấm **➕ Nhân vật mới**, hoặc gõ
     `/themnv Cô Lan - cô giáo chủ nhiệm` (bot tự viết mô tả và gửi prompt tạo ảnh). Nhân vật thêm có nút xoá;
     6 nhân vật chính chỉ sửa được, không xoá.
   - **Giọng nhất quán giữa các clip:** mặc định **Khớp giọng nhân vật** — bot giữ giọng thật trong clip Flow, đo
     cao độ + âm lượng từng câu và so với các câu khác của **cùng nhân vật trong cùng video**: clip đã giống nhau thì
     **không đụng vào**; chỉ câu lệch rõ (≥ 1 nửa cung hoặc ≥ 3 dB) và chắc chắn đúng người nói mới được chỉnh nhẹ.
     Tốc độ nói và khẩu hình giữ nguyên. Muốn kéo mọi video về một giọng nhớ từ video trước: `match_memory: true`.
     Video làm bằng **🎞 Kéo dài** không bị chỉnh giọng (cả video do Flow tạo liền nên đã cùng giọng).
   - **Giọng:** gửi `/giong` → bấm 🔊 để nghe giọng từng người. Muốn chỉnh theo ý: bấm **✏️ Nhập giọng** (hoặc
     **Trả lời** bản nghe thử) và gõ yêu cầu, ví dụ `pitch -10 rate +5`, `cao độ 20 tốc độ -5`, `trầm hơn`,
     `nhanh hơn nhiều`, `giọng nam`. Nhập nhanh một lệnh: `/giong Ông pitch -10 rate -5`.
     Cao độ (pitch, Hz): âm = trầm, dương = cao (−100…+100). Tốc độ (rate, %): âm = chậm, dương = nhanh (−50…+100).
     Mặc định dùng **Giọng cố định**: khi ghép video, bot thay tiếng trong clip bằng giọng riêng của từng nhân vật
     nên mọi clip đều cùng giọng, kể cả clip tạo tay. Bản nghe thử lúc duyệt kịch bản chính là âm thanh thành phẩm.
   - Tất cả được lưu trong `/opt/tiktok-agent/data/nhan_vat.yaml` (sửa bằng nano cũng được; cập nhật code không
     ghi đè). Giá trị ban đầu nằm ở mục `cast:` trong `config.yaml`.
5. Gửi `/kichban` (hoặc chờ 07:00 sáng mai) → bot hỏi **chọn chủ đề**, rồi **chọn độ dài** trước khi viết (chủ đề 1–2:
   2–6 cảnh × 8 giây, gõ nhanh `/kichban 2 4`; chủ đề 3: 30 giây – 2 phút, gõ nhanh `/kichban 3 90`). Kiểm tra VPS đang
   chạy bản nào: `/trangthai` → dòng **🔖 Phiên bản**.
   - **1️⃣ Ký ức tuổi thơ 8x 9x** — theo kế hoạch 30 ngày như trước.
   - **2️⃣ Gia đình – những điều dễ lãng quên** — tình huống gia đình ngày nay (bữa cơm, lời cảm ơn, thời gian bên
     ông bà, điện thoại…), nhắc nhở nhẹ nhàng để cả nhà xem và chia sẻ cho nhau. Không cần kế hoạch 30 ngày: mỗi lần
     bot lấy trụ cột tiếp theo và tự chọn tình huống mới, không trùng video trước. Vẫn **cùng gia đình 6 nhân vật**
     (cùng tên, cùng giọng) nhưng ở **phiên bản hiện đại**: vai, ngoại hình, trang phục và cách nói của cuộc sống
     ngày nay (ông bà nghỉ hưu sống cùng con cháu, bố đi làm văn phòng, con học cấp hai cầm điện thoại…), sống trong
     **một ngôi nhà ngày nay cố định**. Chủ đề 2 **không dùng ảnh mẫu thời xưa** (để khỏi lẫn quần áo cũ) mà dùng ảnh
     mẫu hiện đại riêng:
     - `/nhanvat 2` → thẻ phiên bản hiện đại của từng người, kèm prompt tạo ảnh chân dung hiện đại.
     - Gửi ảnh với chú thích `2 Bà` (hoặc `Bà hiện đại`) → bot lưu làm ảnh mẫu hiện đại của Bà; ảnh cũ vẫn dùng
       cho chủ đề 1.
     - **Trả lời** thẻ hiện đại, gõ `Vai: …` / `Ngoại hình: …` / `Cách nói: …` để sửa.
     Giá trị ban đầu trong `config.yaml`, mục `topics: giadinh:` (`cast`, `setting_en`, `pillars`).
   - **3️⃣ Những lời răn dạy** — **không thoại nhân vật**: một **ảnh nền**, một **giọng đọc** đọc những lời nhắc nhở,
     triết lý sống về các mối quan hệ trong gia đình, **phụ đề chạy theo lời đọc**, nhạc nền nhẹ. **Không cần tạo clip
     trên Flow.** Bấm 3️⃣ → **chọn thời lượng** (30 giây / 45 giây / 1 phút / 90 giây / 2 phút; gõ nhanh
     `/kichban 3 90`) → bài đọc được viết vừa đúng thời lượng đó, giọng văn của người từng trải để người nghe chiêm
     nghiệm. Muốn tự sửa: bấm **✏️ Sửa lời đọc** → chép lời đọc bot gửi, sửa, rồi **Trả lời** tin đó bằng toàn bộ lời đã
     sửa (mỗi dòng một câu) — bot dùng nguyên văn; nút này có cả ở bước giọng đọc (bot đọc lại ngay). Sau khi duyệt
     kịch bản, bot hỏi duyệt lần lượt:
     1. **🖼 Ảnh nền** — hệ thống tự tạo (Gemini `gemini-2.5-flash-image` nếu có `GEMINI_API_KEY`, không thì ảnh miễn
        phí Pixabay). Không ưng: **🔄 Ảnh khác**, **✍️ Tự tạo (lấy prompt)**, **Trả lời** tin ảnh bằng **ảnh của bạn**,
        hoặc **Trả lời** bằng chữ **mô tả ảnh** muốn có. **Tạo ảnh tự động bị lỗi** → bot gửi tin **✋ Tạo ảnh nền
        bằng tay** kèm lỗi và prompt: dán prompt vào Google Flow (chế độ ảnh, dọc 9:16) / Gemini, rồi **Trả lời đúng
        tin đó** bằng ảnh vừa tạo (hoặc bấm **🖼 Lấy ảnh Pixabay** / **🔄 Thử tạo tự động lại**).
     2. **🔤 Chữ & phụ đề** — ảnh minh hoạ dựng trên chính ảnh nền: **🔤 Font đầu / phụ đề / kết**, **🎨 Kiểu phụ đề
        khác**, hoặc mô tả **riêng từng phần**: **✍️ Tả font đầu / ✍️ Tả phụ đề / ✍️ Tả font kết** → **Trả lời** tin bot
        gửi bằng mô tả (vd *câu kết: font có chân trang nhã như lời đề tặng*; *phụ đề: chữ tròn vàng nhạt, to, có nền
        mờ, đặt cao hơn*) — chỉ phần đó đổi. Trả lời thẳng ảnh minh hoạ = mô tả cho cả 3 phần.
     3. **🎙 Giọng đọc** — giọng **Google Chirp 3 HD** (cần khoá ở mục 3.4), nghe riêng giọng. Không ưng →
        **🎛 Phương án giọng**:
        - **Bước 1:** chọn 1 trong 6 phương án — mỗi phương án là 1 giọng Google + mức các lớp sẵn: 👴 Ông cụ từng trải
          (Algenib), 👨 Người cha trầm ấm (Charon), 🎙 Phát thanh viên đêm khuya (Rasalgethi), 👩 Người mẹ dịu dàng
          (Vindemiatrix), 👵 Bà kể chuyện (Gacrux), 🧑 Người anh tâm tình (Achird), và các giọng mẫu đã có → bot đọc
          thử ngay 2 câu đầu của video.
        - **Bước 2:** trên tin nghe thử có 6 hàng: ⏩ tốc độ · 🔊 độ lớn · 🎚 độ trầm · 🪵 độ khàn · 💥 nhấn giọng · ⏸ ngắt
          nghỉ (✅ = mức đang chọn). Bấm để đổi; chỉnh 2–3 lớp rồi bấm **🔊 Nghe thử ngay**.
        - **Bước 3:** ưng thì **✅ Dùng giọng này** (đọc lại video, giọng thành mặc định cho các video sau).
        - **😕 Vẫn chưa ưng** → **Trả lời** tin đó bằng mô tả giọng (vd *giọng ông cụ miền Bắc, khàn, chậm rãi như kể
          chuyện cho cháu* — Claude chọn 1 trong 30 giọng Google + mức các lớp; lời ngắn như *trầm hơn nữa, khàn*,
          *giọng nữ, chậm hơn* áp ngay, miễn phí), hoặc bằng **file ghi âm giọng mẫu**
          (người nói đã đồng ý) — hệ thống sao chép giọng đó (chạy trên VPS, miễn phí; xem `/giongmau`).
        Mọi giọng đều đọc theo **khuôn đọc** (từng vế 6–8 âm tiết, ngắt đều, 2 câu đầu chậm, -16 LUFS); chỉnh khuôn chung
        bằng `/giongdoc`. 6 phương án sửa được trong `config.yaml` → `topics.loiday.voice_options`.
     4. **🎵 Nhạc nền** (nghe giọng + nhạc đúng như video): **🎵 Bài khác**, **📚 Chọn trong thư viện**, **🔇 Không
        nhạc**, **📤 Tải bài mới** (gửi file mp3 trả lời tin đó → bot ghép thử ngay), hoặc **✍️ Mô tả nhạc** →
        **Trả lời** bằng mô tả, vd *piano chậm sâu lắng, nhỏ hơn* — bot chọn bài hợp nhất **trong thư viện nhạc của
        bạn** (theo tên file) và chỉnh mức to nhỏ. Bot không tự sáng tác nhạc: muốn bài mới, gửi file mp3 không bản
        quyền vào bot (đặt tên gợi tả, vd `piano buon.mp3`).
     5. **✅ Duyệt nhạc & dựng video** → bot dựng video (ảnh zoom rất chậm + giọng + phụ đề + chữ ảnh bìa + câu kết) và
        gửi duyệt như thường. **🔁 Làm lại ảnh/chữ/giọng** để quay lại bước ảnh nền.
     Font, kiểu phụ đề và giọng đã chọn được nhớ cho các video chủ đề 3 sau.
     Sau mỗi lần duyệt (kịch bản, ảnh, chữ, **giọng**, nhạc) và khi gửi video, bot gửi kèm **🧭 Tiến độ video** 7 bước:
     ✅ đã xong · 👉 đang chờ bạn (ghi rõ cần bấm gì) · ⏳ bot đang làm · ⬜ còn phải làm — vd sau khi duyệt giọng:
     *✅ Kịch bản · ✅ Ảnh nền · ✅ Chữ & phụ đề · ✅ Giọng đọc · 👉 Nhạc nền · ⬜ Video · ⬜ Đăng TikTok*.
   Gõ nhanh: `/kichban 1`, `/kichban 2`, `/kichban 3`. Không muốn bị hỏi: đặt `topics: ask: false` (luôn chủ đề 1).
   **✍️ Tự nhập kịch bản (cả 3 chủ đề):** ở tin kịch bản bấm **✍️ Tự nhập kịch bản** (chủ đề 3: **✍️ Tự nhập lời
   đọc**) → bot gửi kịch bản hiện tại trong khung để chép (mọi tin đều trả lời được) → sửa hoặc soạn mới → **Trả lời**
   một trong các tin đó bằng **toàn bộ** kịch bản. Chủ đề 1–2 theo mẫu `Cảnh 1: mô tả` + `Tên (cảm xúc): câu thoại`
   (thoại giữ nguyên văn, bot chỉ điền phần tiếng Anh cho prompt clip); chủ đề 3 mỗi dòng một câu đọc. Nhập xong bot
   **tự duyệt và chạy tiếp** các bước sau theo lựa chọn hiện tại (vẫn gửi bản xem/nghe thử): chủ đề 3 chạy tới **video
   thành phẩm**; chủ đề 1–2 tự duyệt nhạc nền + chữ rồi dừng ở **chọn cách tạo clip**. **Đăng TikTok luôn chờ bạn
   bấm.** Muốn tự duyệt từng bước: bấm **🖐 Tôi muốn duyệt từng bước** trên tin tự nhập (bấm lại để bật tự chạy).
   **🔄 Viết chủ đề khác:** viết kịch bản với **trụ cột và chủ đề hoàn toàn mới** (tránh trùng các video đã làm, giữ độ
   dài đã chọn). Muốn sửa trên cùng ý tưởng: **Trả lời** tin kịch bản bằng góp ý. Ở mỗi bước sau cũng có nút **✍️ Tự nhập…**: mô tả ảnh nền, font từng phần,
   giọng đọc, nhạc nền (hoặc gửi file nhạc).
   Sau đó bot gửi **📝 Kịch bản**: thoại từng cảnh, **chữ trên ảnh bìa**
   (thông điệp) và **câu kết** (hiện ở clip cuối). **✅ Duyệt kịch bản** / **🔄 Viết bản khác** / **❌ Bỏ** — hoặc
   Reply để góp ý. Bot ghi nhớ góp ý cho các kịch bản sau.
6. **Bước 2/4 – duyệt nhạc nền:** bot gửi bản nghe thử (một bài chạy liền cả video, tắt dần ở cuối).
   **🎵 Đổi nhạc** để nghe bài khác, **✅ Duyệt nhạc nền** khi ưng. Thư viện trống: gửi file mp3 vào bot, bấm
   **🎧 Nghe thử với bài này**. **Gửi file nhạc bất kỳ lúc nào** (hoặc trả lời đúng tin nhạc nền): bot thêm vào thư viện
   và **dùng ngay** cho video đang chờ nhạc (gửi nghe thử mới); video chủ đề 3 chưa tới bước nhạc thì được giữ cho bước
   đó. Có thêm **📚 Chọn trong thư viện** và **📤 Tải bài mới**. Muốn tả theo ý: **Trả lời** tin nhạc bằng mô tả, vd *nhạc piano buồn hơn*, *nhạc to
   hơn một chút*, *bỏ nhạc* — bot chọn bài trong thư viện (theo tên file) và chỉnh mức nhạc cho video này.
7. **Bước 3/4 – duyệt chữ:** bot gửi **ảnh minh hoạ** 3 phần chữ dựng y như video thật: chữ ảnh bìa (đầu video),
   phụ đề, câu kết (cuối video). Bấm **🔤 Font đầu / Font phụ đề / Font kết** để thử font khác (9 font đủ dấu tiếng
   Việt), **🎨 Kiểu phụ đề khác** (màu, cỡ, nền mờ, vị trí), hoặc **Trả lời** ảnh bằng mô tả, vd *phụ đề vàng, chữ to
   hơn, có nền mờ; font viết tay cho câu kết*, hoặc mô tả riêng từng phần bằng **✍️ Tả font đầu / phụ đề / kết**.
   Ưng thì **✅ Duyệt chữ**. Lựa chọn được nhớ cho các video sau; xem/đổi
   bất kỳ lúc nào bằng `/font`.
8. **Bước 4/4 – chọn cách tạo clip:** lúc này bot mới gửi prompt, tuỳ cách bạn chọn:
   - **🤖 Tự động bằng Gemini** (trả phí, hỏi duyệt ngân sách).
   - **🎞 Tay – Flow kéo dài, gửi 1 video:** bot gửi **prompt đầy đủ cho Đoạn 1** và các **prompt kéo dài** cho
     đoạn 2, 3…; bạn làm hết trong Flow thành **một video hoàn chỉnh** rồi gửi lại **đúng 1 video**. Bot **không cắt,
     không ghép**, chỉ thêm nhạc nền, phụ đề, chữ ảnh bìa và câu kết. Hình và giọng liền mạch nhất — nên dùng cách này.
   - **🧩 Tay – Flow clip độc lập, gửi từng clip:** bot gửi mỗi cảnh một prompt 8 giây riêng; bạn gửi lại từng clip,
     bot ghép theo thứ tự.
   Đổi cách làm bất cứ lúc nào bằng nút ở cuối loạt prompt (clip đã gửi theo cách cũ sẽ bị bỏ). Muốn đổi **hình ảnh /
   hành động / âm thanh** của một cảnh (hoặc đoạn kéo dài): **Trả lời** tin prompt đó bằng mô tả, vd *cho cảnh này lúc
   hoàng hôn, máy quay chậm hơn* — bot viết lại prompt (giữ nguyên nhân vật, thoại, phần nối tiếp). Xem mục
   **"Tạo clip trên iPad"** ngay dưới.
9. Đủ clip (hoặc nhận video kéo dài) → bot dựng video: nhạc nền xuyên suốt từ đầu đến cuối, phụ đề, **chữ thông điệp
   ở giây đầu (ảnh bìa)**, **câu kết ở đoạn kết**. Bot gửi **🎞 Video** kèm **🖼 ảnh bìa**.
10. **✅ Duyệt & đăng TikTok** → bot gửi lên các kênh đã kết nối rồi **đọc trạng thái thật từ TikTok** (chờ tối đa
   `tiktok: status_wait_sec` giây): *📥 đã vào hộp thư TikTok*, *✅ đã đăng*, *⏳ đang xử lý* hoặc *❌ lỗi* kèm lý do
   và cách sửa (vd hộp thư có quá nhiều bản nháp chưa đăng, phiên đăng nhập hết hạn → `/tiktok`). Sau khi đăng luôn có
   **🔁 Đăng lại TikTok** và **🔎 Kiểm tra trạng thái**. **🔁 Thay clip** nếu muốn đổi clip.
   (Đăng vào hộp nháp: mở app TikTok → **Hộp thư** → thông báo bản nháp → hoàn tất đăng; chọn ảnh bìa ở giây đầu.)

### 🎞 Cách kéo dài (Extend) – gửi 1 video (khuyên dùng)

1. Safari → **labs.google/flow** → **New project**, khung **dọc 9:16**.
2. **Đoạn 1:** bấm **+ Ingredients**, thêm ảnh mẫu các nhân vật bot gửi; chạm khung **🎬 Đoạn 1 (prompt đầy đủ)** để
   sao chép → dán → tạo.
3. **Đoạn 2, 3…:** trên clip vừa tạo bấm **Extend** (kéo dài / *Add to scene*), dán **🔁 prompt kéo dài** của đoạn đó →
   tạo. Đoạn nào chưa ưng thì tạo lại đoạn đó trước khi kéo tiếp. Gõ `/clip 2` để bot gửi lại prompt đoạn 2.
4. Xong hết: tải về **toàn bộ video** (Scene builder → Download), rồi **Trả lời** tin **📥 Gửi video kéo dài** bằng
   đúng 1 video đó. Bot dựng ngay (không cần gửi từng đoạn, không ghép).

### 🧩 Cách clip độc lập – tạo trên iPad với Google Flow (≈5 phút/ngày, miễn phí)

1. Safari → **labs.google/flow** → đăng nhập Google → tạo **New project**.
   (Nếu trang báo không hỗ trợ: bấm **aA** trên thanh địa chỉ → **Yêu cầu trang web cho máy tính**.)
2. Trên Telegram, **chạm vào khung prompt cảnh 1** → prompt tự sao chép.
3. Trong Flow: chọn chế độ tạo video, **dán prompt**, chọn tỉ lệ **dọc 9:16**, bấm **+ Ingredients** và thêm
   **ảnh mẫu của đúng các nhân vật ghi ở dòng "🧩 Ingredients"** dưới cảnh đó (bot gửi sẵn các ảnh này trước
   các prompt) → **Tạo**.
4. Clip xong → bấm **Tải xuống** → lưu vào **Ảnh** hoặc **Tệp**.
   **Để các cảnh nối liền:** tạo đúng thứ tự Cảnh 1 → 2 → 3…; gửi clip cảnh trước cho bot. Với cảnh 2 trở đi dùng
   **Frames to Video:** đặt **khung cuối** bot gửi làm khung bắt đầu, thêm cùng các ảnh nhân vật ở *Ingredients*,
   dán prompt (prompt từ cảnh 2 mở đầu bằng "CONTINUATION…" để giữ đúng người, chỗ, ánh sáng, góc máy).
   (Muốn dùng Extend thì chọn cách **🎞 Kéo dài** ở trên — gửi 1 video, không phải cắt từng đoạn.)
   Prompt yêu cầu clip **không tự có nhạc**; nhạc nền do bot thêm liền một bài cho cả video. Giọng trong clip giữ nguyên.
5. Telegram → **chạm giữ tin "Cảnh 1"** → **Trả lời** → biểu tượng 📎 → chọn clip → Gửi.
6. Bot trả lời "đã nhận cảnh 1 (1/4)" và gửi **khung hình cuối của cảnh 1**. Với cảnh 2, nếu Flow có chế độ
   *Frames to Video*, dùng ảnh này làm **khung bắt đầu** để hai cảnh nối liền mạch.
7. Lặp lại cho cảnh 2, 3, 4. *(Cách nhanh: tạo xong cả 4 clip rồi gửi một lượt theo đúng thứ tự cảnh 1→4.)*

> Bot chỉ tải được clip **≤ 20 MB** (giới hạn của Telegram). Clip 8 giây của Flow thường nhỏ hơn mức này.
> Hết lượt miễn phí trong ngày? Làm tiếp vào hôm sau — bot vẫn chờ. Gõ `/clip` để bot gửi lại các prompt.
> Không muốn tạo tay: nếu bạn điền `GEMINI_API_KEY` vào `.env`, bot hiện thêm nút **🤖 Tạo tự động (≈ $0.76)** — bấm sẽ hỏi duyệt ngân sách trước.

---

### 🎵 Nhạc nền, độ dài cảnh và đoạn kết (chỉnh trong `config.yaml`, mục `video:`)

- **Không cắt clip 8 giây** (`keep_full_clip: true`): mỗi cảnh dài bằng clip AI thật, hoặc bằng lời đọc nếu lời dài
  hơn (khi đó clip được làm chậm tối đa `max_stretch`). Lời đọc của mỗi cảnh luôn bắt đầu ngay đầu cảnh đó; phụ đề
  chạy theo. Tiếng nền của clip (gió, chim…) giữ lại nhỏ dưới lời đọc (`clip_ambient_volume: 0.35`).
- **Mức nhạc tự cân** (`music_level: "auto"`): nhạc luôn nằm dưới giọng trong clip khoảng `music_below_voice_db: 12`
  dB (muốn nhạc to hơn: giảm số này, vd 9), bài nhạc nhỏ được tự tăng, bài to tự giảm; không bao giờ tụt dưới mức nghe
  được. Ở điểm nối giữa các clip chỉ có 3 mili giây chống tiếng "tách" (`clip_edge_fade_ms: 3`), không làm hụt tiếng.
- **Nhạc nền liên tục:** một bài chạy từ giây 0 đến hết video, bài ngắn thì lặp lại có nối mềm
  (`music_crossfade: 1.5`). Mức nền `music_volume: 0.22`; khi có người nói nhạc chỉ hạ nhẹ, không bao giờ dưới
  `music_floor: 0.5` (50%); tiếng mưa, gió trong clip không làm nhạc nhỏ đi.
- **Luôn có nhạc:** nếu thư viện `/nhac` trống, bot báo "chưa có nhạc nền" trong tin duyệt video. Sau khi ghép, bot tự
  đo nhạc từng đoạn 8 giây; đoạn nào nhỏ hơn `music_min_dbfs: -35` thì bot cảnh báo để bạn đổi bài hoặc tăng
  `music_volume`.
- **Đoạn kết** (`outro_sec: 3.5`): giữ khung cuối, zoom-out rất chậm, mờ dần sang tối ấm; nhạc lên đủ mức rồi tắt dần
  trong `music_fade_out: 2.5` giây cuối (không đè lời thoại). Muốn có chữ giữa màn hình: `outro_text: "Bạn còn nhớ
  không?"`. Đặt `outro_sec: 0` để bỏ đoạn kết.
- Giọng thoại / lời đọc **không bị đổi âm lượng hay tốc độ** khi trộn. Bản nghe thử trên Telegram trộn y như video thật.

## Bước 10. Dùng Claude để sửa/nâng cấp dự án ngay trên iPad

1. Safari → **claude.ai/code** → kết nối GitHub → chọn repo **Claude--code-lab**.
2. Gõ yêu cầu bằng tiếng Việt, ví dụ:
   - "Đổi giọng đọc sang giọng nam"
   - "Thêm kênh đối thủ abc123 vào config.yaml"
   - "Cho bot gửi kịch bản lúc 6 giờ sáng"
3. Claude sửa code và tạo Pull Request → bạn xem và bấm **Merge** trên GitHub.
4. Cập nhật lên VPS: Termius →
   ```bash
   cd /opt/tiktok-agent && bash deploy/install.sh
   ```
   Nếu thay đổi nằm trong file workflow n8n (`n8n/workflows/tiktok-agent.json`), chạy:
   `UPDATE_WORKFLOW=1 bash deploy/install.sh` (lệnh này **ghi đè** các chỉnh sửa bạn làm tay trong giao diện n8n).

**Những thứ thường muốn chỉnh:**

| Muốn đổi | Ở đâu |
|---|---|
| Giờ gửi kịch bản / kiểm tra kế hoạch | Giao diện n8n → mở workflow → node "07:00 – gửi kịch bản" / "06:30 – kiểm tra kế hoạch" → sửa Cron (vd `0 6 * * *` = 6:00) → **Save** + **Publish** |
| Kênh đối thủ, giọng đọc, số cảnh (3 cảnh ≈ 24 giây), ngân sách, kênh TikTok | `config.yaml`, rồi `docker compose restart worker` |
| Khoá API | `.env`, rồi `bash deploy/install.sh` |

---

## 📋 Danh sách lệnh Telegram

| Lệnh | Tác dụng |
|---|---|
| `/kehoach` | Lập kế hoạch 30 ngày mới (tự chạy khi kế hoạch cũ còn ≤ 2 ngày) |
| `/kichban` | Viết kịch bản: chọn chủ đề 1 Ký ức / 2 Gia đình / 3 Lời răn dạy (gõ nhanh `/kichban 3`; bình thường bot hỏi lúc 07:00) |
| `/clip` | Gửi lại tất cả prompt clip; `/clip 2` gửi riêng cảnh 2 (khi thiếu tin) |
| `/tansuat N` | Tần suất ra video: N ngày 1 kịch bản (vd `/tansuat 2`), áp dụng từ ngày mai; `/tansuat` xem lịch |
| `/socanh N` | Số cảnh mỗi video (2–6; mỗi cảnh 8 giây), vd `/socanh 4` ≈ 32 giây; áp dụng từ kịch bản tiếp theo |
| `/doithu`, `/kenhmau` | Xem/sửa kênh đối thủ và kênh mẫu: `/doithu them @kenh` (hoặc dán link TikTok), `/doithu xoa @kenh`, `/kenhmau dat @kenh` → bấm **🔄 Lập kế hoạch mới** |
| `/font` | Xem/đổi font chữ đầu video, phụ đề, câu kết (ảnh minh hoạ); `/font ket pacifico` đặt nhanh |
| `/nhanvat` | 6 nhân vật cố định: ảnh mẫu, ngoại hình, cách nói (Trả lời thẻ để sửa) |
| `/giong` | Nghe/đổi giọng từng nhân vật; `/giong Ông pitch -10 rate -5` hoặc `/giong Bé Na cao hơn` để nhập cao độ/tốc độ |
| `/giongdoc` | Giọng đọc chủ đề 3 Lời răn dạy: **🎛 Phương án giọng** (6 giọng, chỉnh tốc độ / độ lớn / độ trầm / độ khàn / nhấn giọng / ngắt nghỉ, nghe thử, dùng); **🔊 Nghe thử khuôn đọc** (2 câu mẫu), chỉnh nhanh cao độ, tốc độ, độ dài ngắt; `/giongdoc pitch -12 rate -18 ngat 1.2`, `/giongdoc macdinh` |
| `/giongmau` | **Giọng mẫu** cho chủ đề 3: trả lời tin này bằng file ghi âm / tin nhắn thoại (10–60 giây, phòng yên tĩnh) → bấm **✅ Tôi xác nhận** (người nói là bạn hoặc đã đồng ý) → video đọc bằng đúng giọng đó, giữ nhịp và chỗ ngắt của người nói. Cũng có thể trả lời tin **bước giọng đọc** bằng file mẫu |
| `/themnv Tên - vai` | Thêm nhân vật mới (vd `/themnv Cô Lan - cô giáo`); hoặc gửi ảnh chú thích `Tên - vai` → ➕ Nhân vật mới |
| 📷 Gửi ảnh + chú thích | Ảnh mẫu cho một nhân vật, chú thích là tên, vd `Ông`, `Bé Na` |
| `/nhac` | Thư viện nhạc nền; gửi file mp3/m4a vào chat để thêm |
| `/drive` | Kết nối Google Drive / xem link file kịch bản đã duyệt / đồng bộ lại |
| `/phongcach` | Xem/sửa mô tả phong cách kênh mẫu (`/phongcach` + mô tả mới) |
| `/trangthai` | Kế hoạch, video đang chờ, kênh TikTok đã kết nối |
| `/ngansach` | Chi phí tháng này của từng dịch vụ |
| `/tiktok` | Lấy link kết nối tài khoản TikTok |

## 🛠 Lệnh quản trị VPS (gõ trong Termius sau `sudo -i` và `cd /opt/tiktok-agent`)

| Việc | Lệnh |
|---|---|
| Xem tình trạng các dịch vụ | `docker compose ps` |
| Xem log worker (lỗi Claude, ghép video, TikTok) | `docker compose logs -f --tail 100 worker` (thoát: Ctrl+C) |
| Xem log n8n | `docker compose logs -f --tail 100 n8n` |
| Khởi động lại tất cả | `docker compose restart` |
| Cập nhật code mới từ GitHub | `bash deploy/install.sh` |
| Sao lưu dữ liệu (kế hoạch, kịch bản, token TikTok) | `tar czf ~/backup-$(date +%F).tgz data .env config.yaml` |

## 🆘 Xử lý sự cố

| Hiện tượng | Cách xử lý |
|---|---|
| Bot không trả lời | `docker compose ps` xem 3 dịch vụ có *running*; chạy lại `bash deploy/install.sh` (đăng ký lại webhook). Mở n8n → **Executions** xem lần chạy lỗi ở node nào. |
| Script báo "Chưa vào được https://…" | Chưa mở cổng 80/443 trên trang quản lý VPS (Bước 4, Cách A mục 3). Mở xong chạy lại script. |
| Bot báo "⚠️ n8n không gọi được worker" | `docker compose logs --tail 50 worker` để xem lỗi; thường do sai khoá trong `.env`. |
| "Chưa có kế hoạch" / không thấy kịch bản 07:00 | Kế hoạch đang chờ bạn duyệt, hoặc yêu cầu ngân sách chưa được duyệt. Gõ `/trangthai`. |
| Lỗi giọng đọc "No audio was received" | Dịch vụ giọng đọc miễn phí chập chờn. Bấm **🔁 Thử lại** trên tin báo lỗi sau vài phút. |
| Clip gửi lên báo lỗi tải file | Clip > 20 MB. Tải clip ở chất lượng thấp hơn (720p) rồi gửi lại. |
| Đăng TikTok lỗi `scope`/`token` | Gõ `/tiktok` và kết nối lại tài khoản. Kiểm tra tài khoản đã được thêm vào Sandbox (Bước 8.6). |
| Muốn tắt hẳn hệ thống | `docker compose down` (dữ liệu vẫn giữ trong `data/`). |

## 🔒 Bảo mật

- Khoá API chỉ nằm trong `/opt/tiktok-agent/.env` trên VPS (quyền 600) — không có trong GitHub.
- Bot chỉ nhận lệnh từ `TELEGRAM_CHAT_ID` của bạn; webhook Telegram có mã bí mật riêng.
- Worker không mở ra Internet (chỉ n8n gọi được, có mật khẩu nội bộ); riêng đường dẫn `/tiktok/callback` công khai để TikTok trả token về.
- Đặt mật khẩu mạnh cho tài khoản n8n. Đừng chia sẻ địa chỉ n8n công khai.
