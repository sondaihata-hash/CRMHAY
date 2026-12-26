# CRM Facebook - Deployment Guide (Render + Mắt Bào)

Hướng dẫn chi tiết deploy CRM lên Render và cấu hình domain `crmhay.cloud`.

## Tự động triển khai lên máy Windows

Workflow `.github/workflows/ci.yml` chạy kiểm thử backend trên mọi lần push và
pull request. Khi push lên `main`, nếu kiểm thử thành công, workflow triển khai
đến máy Windows qua self-hosted GitHub Actions runner. Máy phải đang bật và
runner phải hoạt động; runner được chạy dưới cùng tài khoản Windows có cấu hình
các biến môi trường production `DATABASE_URL` (PostgreSQL) và `CRM_SECRET_KEY`.
Không đưa các giá trị bí mật vào workflow hoặc Git.

Runner cần có các nhãn `self-hosted`, `Windows`, `X64` và `crmhay-production`.
Trên máy Windows, đặt runner tại `%USERPROFILE%\actions-runner` và cấu hình
shortcut trong Startup của tài khoản production để chạy `run.cmd` cùng
`scripts/run_crm_watchdog.py`; runner và watchdog sẽ kế thừa cấu hình môi
trường của tài khoản đó.
Watchdog tự chạy Waitress lại nếu ứng dụng dừng; tiến trình CRM do watchdog
quản lý nên tiếp tục chạy sau khi job GitHub Actions kết thúc. Watchdog kiểm
tra `/healthz` mỗi 5 giây, chờ tối đa 90 giây khi khởi động và khởi động lại
tiến trình sau 3 lần kiểm tra liên tiếp thất bại; watchdog không can thiệp khi
đang triển khai. Runner/watchdog chỉ chạy khi tài khoản đã đăng nhập; máy phải
bật và có kết nối mạng.
`scripts/deploy_windows.ps1` cài dependencies, giữ nguyên thư mục `instance`,
sao lưu phiên bản đã triển khai, khóa watchdog trong lúc cập nhật và chỉ xóa
bản sao lưu sau khi `/readyz` trả HTTP 200; nếu triển khai lỗi, script khôi
phục phiên bản trước. Cần đăng ký runner và cấu hình Startup một lần trước khi
workflow có thể triển khai.

### Kho Media cho AI Marketing trên Windows

Để AI Marketing đọc tư liệu từ thư mục nội bộ, cấu hình biến môi trường trong
tài khoản Windows chạy CRM (không ghi vào Git):

```text
CRM_MARKETING_MEDIA_ROOTS=E:\\HAY DÙNG
```

Bộ quét đi qua các thư mục con nhiều tầng, giữ nguyên cấu trúc gốc và chỉ lập
chỉ mục metadata. Hệ thống nhận diện thương hiệu IHATA/ROSAROCK, mã mẫu có
dạng IB24 302 hoặc R26 036 và nhóm tư liệu dựa trên tên thư mục/tệp như
Hình ảnh, Video, Mẫu sơn, Thi công, Công trình, Catalogue, Quảng cáo.
Đây là phân loại theo tên, không phân tích nội dung hình/video nên nhãn có thể
cần Admin kiểm tra lại. Tệp gốc không bị sửa, di chuyển hay xóa.

API quản trị đọc danh sách tại `/marketing/media/library`. Kết quả giới hạn
500 tệp mỗi lượt, chỉ hỗ trợ ảnh JPG/PNG/WebP/GIF và video MP4/MOV/WebM/M4V;
không trả đường dẫn tuyệt đối hoặc nội dung tệp. Cấu hình chỉ chấp nhận thư mục
được khai báo bởi quản trị viên; không nhận đường dẫn do người dùng gửi qua
request. Sau khi thêm biến môi trường, khởi động lại CRM để áp dụng.

### Cập nhật CRM Mobile

API Mobile dùng bearer token theo tổ chức và chỉ cho phép Sales thao tác trên
khách hàng được giao. Khi phát hành APK mới, đặt `CRM_MOBILE_VERSION` và
`CRM_MOBILE_DOWNLOAD_URL` trong Environment; URL tải phải dùng HTTPS. Nếu chưa
cấu hình URL, API trả `download_url: null` và ứng dụng không đề nghị tải bản
cập nhật.

## Bước 1: Deploy lên Render

> Bản `render.yaml` chỉ tạo Web Service để tương thích Render Free. Hãy dùng
> một PostgreSQL bên ngoài (Neon, Supabase hoặc Render Database trả phí) và
> đặt connection string vào `DATABASE_URL`. PostgreSQL là nơi lưu dữ liệu
> bền vững: không dùng SQLite nội bộ của Render vì nó bị mất sau redeploy/restart.
> Sau mỗi lần quét, ứng dụng cũng xuất `customers-backup.json` để có bản sao
> phục hồi. Trên Render, bản JSON này chỉ là bản sao; dữ liệu chính là PostgreSQL.

### 1.1 Commit và push Procfile
Ensure `Procfile` và `requirements.txt` đã push lên GitHub:

```bash
git add Procfile requirements.txt
git commit -m "Add deployment config"
git push
```

### 1.2 Tạo Web Service trên Render
1. Đăng nhập [Render](https://render.com)
2. Dashboard → **New** → **Web Service**
3. Connect GitHub → chọn repo `sondaihata-hash/CRMHAY`
4. Điền:
   - **Name**: tên service (VD: `crmhay` hoặc `crmhay-demo`)
   - **Branch**: `main`
   - **Build Command**: (để trống — Render tự detect `pip install`)
   - **Start Command**: `gunicorn app:app --bind 0.0.0.0:$PORT`
   - **Instance Type**: Free (OK cho test)
5. Click **Create Web Service** → chờ deploy (2–3 phút)

### 1.3 Sau deploy thành công
- Render sẽ cung cấp URL tạm: `https://your-service-name.onrender.com`
- Ghi lại **tên service** (VD: `crmhay`) — bạn sẽ dùng trong bước DNS.

**Checkpoint**: Mở `https://your-service-name.onrender.com` trong trình duyệt → kiểm tra CRM chạy được chưa.

### 1.4 Tạo tài khoản Admin lần đầu

Trước khi deploy, thêm các biến môi trường sau trong Render Web Service:

```text
CRM_SECRET_KEY=<chuỗi ngẫu nhiên dài, tối thiểu 32 ký tự>
CRM_ADMIN_USERNAME=<tên đăng nhập Admin>
CRM_ADMIN_PASSWORD=<mật khẩu mạnh, tối thiểu 8 ký tự>
CRM_HOTLINE_NUMBERS=0707866676,0901234567,0281234567
```

Lần khởi động đầu tiên sẽ tạo tài khoản Admin từ các biến này. Mật khẩu chỉ
được lưu dưới dạng hash trong database. Sau khi đăng nhập và tạo các tài khoản
Sales, có thể xoá hoặc thay đổi biến `CRM_ADMIN_PASSWORD`; ứng dụng không ghi
đè tài khoản Admin đã tồn tại.

Sales đăng nhập tại cùng địa chỉ CRM. Admin vào **Tài khoản Sales** để tạo,
chỉnh sửa tên đăng nhập/tên hiển thị, đặt lại mật khẩu, khóa/mở khóa tài khoản
và vào hồ sơ khách để phân công. Khách chưa phân công
chỉ hiển thị cho Admin; khi chuyển khách, Sales cũ mất quyền xem khách và các
đơn hàng lịch sử của khách đó.

`CRM_HOTLINE_NUMBERS` là danh sách số tổng đài/số cửa hàng, phân cách bằng dấu
phẩy. Khi đồng bộ Facebook, CRM chỉ đọc số trong message có sender là khách và
loại các số trong danh sách hotline. Mỗi lần ứng dụng khởi động, CRM cũng tự
dọn các số hotline từng bị lưu nhầm trên hồ sơ khách. Nếu số hotline thay đổi,
cập nhật biến môi trường rồi khởi động lại dịch vụ hoặc chạy lại **Đồng bộ dữ
liệu Facebook**.

Mặc định mỗi Page sẽ quét tối đa 5.000 cuộc hội thoại (tối đa cấu hình 10.000),
và CRM tự đi qua tất cả các trang phân trang của Facebook. Có thể đặt
`FACEBOOK_SYNC_CONVERSATION_LIMIT` và `FACEBOOK_SYNC_PAGE_LIMIT` (tối đa 20)
trong Environment. CRM lấy 25 cuộc hội thoại mỗi lượt gọi API để quét nhanh dữ
liệu lớn; các tin nhắn trong từng hội thoại vẫn được phân trang đầy đủ. Nếu cần
giới hạn một lần chạy vì quota Facebook, đặt `FACEBOOK_SYNC_API_CALL_LIMIT`
(từ 1 đến 10.000; mặc định 10.000).
Lần đầu CRM quét toàn bộ lịch sử trong giới hạn cấu hình và lưu hội thoại mới
nhất làm mốc cho từng Page. Các lần sau quét hội thoại mới/được cập nhật cho tới
mốc lần trước, rồi dừng; nếu Facebook không còn trả về mốc đó, CRM quét lại để
thiết lập mốc mới. Mỗi hội thoại được nhập khách hàng và lưu cursor ngay sau khi
xử lý, không giữ toàn bộ kết quả của cả lượt quét trong bộ nhớ.

### Tự động lấy nơi ở từ Messenger

Khi đồng bộ, CRM nhận diện một số địa danh phổ biến từ nội dung tin nhắn và
chuẩn hóa trường `location` ("Sống ở") mà Meta cấp qua API làm nguồn dự phòng.
Trong mỗi lần đồng bộ khách hàng, CRM yêu cầu trường `location{name}` từ hồ sơ
Facebook; tính năng này được bật mặc định và có thể tắt bằng
`FACEBOOK_FETCH_PROFILE=false`. Nếu tin nhắn không nêu nơi ở, CRM dùng vị trí
hồ sơ khi Meta trả về; nếu có địa chỉ trong tin nhắn thì ưu tiên thông tin đó.
Ứng dụng Meta và token phải được cấp quyền đọc hồ sơ tương ứng. Lỗi đọc profile
được ghi vào log và không làm hỏng lượt đồng bộ. CRM không suy đoán địa danh
không nhận diện được, cũng không dùng quê quán, nơi làm việc hoặc trường học.

### Lịch đồng bộ khách hàng và Messenger trên Render/Koyeb

Các manifest `render.yaml` và `koyeb.yaml` bật
`CRM_ENABLE_LOCAL_FACEBOOK_SCHEDULER=1`. Đồng bộ khách hàng tự chạy lúc 06:00,
12:00 và 18:00 theo giờ Việt Nam; hộp thư Messenger là tác vụ riêng, chạy khi
máy chủ khởi động và theo chu kỳ 5 phút. Hai loại tác vụ có trạng thái riêng,
không chặn nút đồng bộ khách hàng của nhau. Cơ chế lịch dùng một thread trong
tiến trình web, vì vậy chỉ chạy **một instance/replica CRM** cho mỗi database.
Không bật biến này đồng thời trên nhiều replica vì có thể tạo các lượt đồng
bộ trùng nhau.
Nếu triển khai nhiều replica hoặc dùng Redis/Celery, cần triển khai một
scheduler/worker chuyên biệt có khóa phân tán trước khi mở rộng; hiện tại
ứng dụng chủ động không khởi chạy local scheduler khi Celery được cấu hình.

### Tin nhắn Facebook Messenger trong hồ sơ khách hàng

CRM hiển thị hội thoại Messenger trong hồ sơ của từng khách hàng; người dùng có
thể đọc lịch sử, trả lời bằng chữ hoặc ảnh/PDF ngay tại hồ sơ. Tin nhắn mới
được nhận qua Meta Webhooks và hội thoại đang mở tự làm mới mỗi 12 giây. Lịch
sử đồng bộ ban đầu lấy tối đa 500 hội thoại mỗi lần và tối đa 25 tin gần nhất
trong mỗi hội thoại. Phân công, nhãn, trạng thái và đã đọc/chưa đọc là thông
tin quản lý riêng trong CRM. Admin cấu hình webhook và đồng bộ Page tại
**Cài đặt → Cấu hình & đồng bộ Messenger**.

Mục **Tin nhắn** trên thanh điều hướng mở hộp thư tổng hợp. Admin xem mọi hội
thoại trong tổ chức; Sales chỉ xem hội thoại của khách hàng được giao cho mình.
Huy hiệu đỏ hiển thị số hội thoại chưa đọc, cập nhật mỗi 15 giây và giảm khi
Sales/Admin mở hội thoại.

1. Đảm bảo máy chủ CRM đã có Page Access Token hoặc System User Token trong
   cấu hình hệ thống (Environment hoặc cài đặt token hiện có), không phải tại
   trang thông tin công ty. Meta yêu cầu Page token với các quyền phù hợp, gồm
   `pages_messaging`, `pages_show_list`, `pages_manage_metadata`,
   `pages_read_engagement` và quyền phụ thuộc `business_management`; người dùng
   cấp quyền cũng cần tác vụ Page `MESSAGING` và `MODERATE`.
2. Vào **Cài đặt → Cấu hình & đồng bộ Messenger**. Nhập Meta App Secret và
   Verify Token rồi lưu. Bí mật được ẩn trong giao diện; nếu cấu hình cùng tên
   trong Environment thì Environment được ưu tiên.
3. Tại trang cấu hình, bấm **Đồng bộ hội thoại** để liên kết các Page hiện có
   và tải lịch sử gần nhất.
4. Trong Meta App Dashboard, cấu hình Webhooks với Callback URL hiển thị trong
   trang Cấu hình Messenger, dùng đúng Verify Token đã lưu, chọn đối tượng Page và đăng ký ít
   nhất các trường `messages`, `messaging_postbacks` và `message_reads`. Bật
   ứng dụng ở chế độ Live và hoàn tất quyền/duyệt ứng dụng cần thiết để nhận
   tin từ khách hàng thực tế.

### Chuông thông báo trong CRM

Chuông ở thanh điều hướng hiển thị thông báo được lưu trong CRM khi có khách
hàng mới, hồ sơ khách hàng thay đổi, khách đặt cọc hoặc thanh toán đủ đơn.
Thông báo được cập nhật tự động mỗi 15 giây và có thể đánh dấu đã đọc. Quản trị
viên nhận thông báo trong tổ chức; Sales chỉ nhận thông báo về khách hàng được
giao cho mình.

CRM mặc định dùng Graph API `v27.0`; có thể đổi bằng biến môi trường
`FACEBOOK_GRAPH_API_VERSION`. Tin gửi đi dùng loại `RESPONSE`: khách phải là
người khởi tạo hội thoại và phần lớn trường hợp chỉ được trả lời trong cửa sổ
nhắn tin 24 giờ (một số tương tác quảng cáo có thể mở cửa sổ khác). Nếu Meta
từ chối do quyền, token hoặc chính sách thời gian, CRM sẽ hiển thị lỗi API thay
vì báo gửi thành công. Tệp gửi đi hỗ trợ JPG, PNG, GIF, WebP và PDF, tối đa
7 MB; gửi tệp và lời nhắn chữ thành hai tin riêng.

### Kết nối thanh toán PayOS cho đơn hàng

Thêm các biến môi trường sau vào dịch vụ CRM:

```text
PAYOS_CLIENT_ID=<Client ID từ PayOS>
PAYOS_API_KEY=<API Key từ PayOS>
PAYOS_WEBHOOK_SECRET=<Checksum Key của PayOS>
```

`PAYOS_CHECKSUM_KEY` cũng được hỗ trợ thay cho `PAYOS_WEBHOOK_SECRET`. Không
dùng API Key làm checksum key. Đặt URL webhook trong cấu hình PayOS thành
`https://<domain-CRM>/api/payos/webhook`. Sau khi ứng dụng chạy lại, trang chi
tiết đơn hàng có thể tạo liên kết PayOS và mã QR; PayOS gửi webhook đã ký để
CRM tự cập nhật trạng thái thanh toán. Trang thanh toán theo token là công khai,
không yêu cầu khách đăng nhập. Khi sửa số tiền đơn đang có liên kết chờ thanh
toán, CRM sẽ yêu cầu PayOS hủy liên kết cũ trước; nếu PayOS không xác nhận, việc
sửa được dừng để tránh sai lệch công nợ. Không chia sẻ các giá trị bí mật này.

### 1.5 Đặt lại mật khẩu Admin trên Render Free

Nếu Admin đã tồn tại và quên mật khẩu, vào **Render → Web Service → Environment**
và thêm tạm thời:

```bash
CRM_ADMIN_RESET_PASSWORD=<mat-khau-moi>
```

Sau khi deploy lại, đăng nhập bằng mật khẩu mới rồi **xoá ngay** biến
`CRM_ADMIN_RESET_PASSWORD` và deploy lại lần nữa. Biến này chỉ áp dụng cho
username trong `CRM_ADMIN_USERNAME`.

Không cần Render Shell. Nếu username là `admin`, cấu hình sẽ gồm:

```bash
CRM_ADMIN_USERNAME=admin
CRM_ADMIN_RESET_PASSWORD=<mat-khau-moi>
```

### 1.6 Bổ sung nơi ở từ Facebook Profile (tuỳ quyền ứng dụng)

CRM luôn ưu tiên nơi ở khách tự ghi trong tin nhắn. Với khách không ghi nơi ở,
có thể bật fallback từ Facebook Profile API bằng biến môi trường:

```text
FACEBOOK_FETCH_PROFILE=true
```

Trên Render, thêm biến này tại **Environment** của Web Service rồi redeploy.
Ứng dụng sẽ yêu cầu thêm trường `location{name}` khi đọc hồ sơ khách và chỉ dùng
dữ liệu đó nếu tin nhắn không có nơi ở. Tính năng này cần token/Page và ứng dụng
Facebook được cấp quyền phù hợp; nếu Facebook trả lỗi quyền, CRM vẫn đồng bộ
khách bình thường và để trống nơi ở, không tự đoán theo số điện thoại.

---

## Bước 2: Cấu hình DNS (Domain Pointing)

Bạn có 2 lựa chọn quản lý DNS:

### **Lựa Chọn A: Dùng Mắt Bào DNS (đơn giản, nhanh)**

1. Đăng nhập [Mắt Bào](https://manage.matbao.net)
2. Chọn domain `crmhay.cloud` → tab **Bản ghi DNS**
3. Tạo record CNAME:
   - **Type**: CNAME
   - **Host**: `www`
   - **Value**: `your-service-name.onrender.com` (thay thế `your-service-name`)
   - **TTL**: 3600
   - Click **Lưu**

4. (Optional) Trỏ apex (`crmhay.cloud`):
   - Tạo A record hoặc ANAME (nếu Mắt Bào hỗ trợ), hoặc
   - Sử dụng redirect từ apex → www (trong DNS management Mắt Bào)
   - Hoặc dùng Cloudflare (Lựa Chọn B)

5. **Chờ DNS propagate** (5–30 phút)

### **Lựa Chọn B: Dùng Cloudflare DNS (flexible, miễn phí)**

1. [Tạo tài khoản Cloudflare](https://www.cloudflare.com) (nếu chưa có)
2. Add site → chọn `crmhay.cloud`
3. Cloudflare sẽ cung cấp 2 Nameservers (VD: `xxx.ns.cloudflare.com`, `yyy.ns.cloudflare.com`)
4. Đăng nhập Mắt Bào → `crmhay.cloud` → tab **Name Server**
   - Chọn **Sử dụng Name Server tuỳ chỉnh**
   - Nhập 2 nameserver của Cloudflare
   - Click **Lưu thay đổi**
   - **Chờ propagate** (có thể mất 24h)

5. Trở lại Cloudflare → DNS → tạo records:
   - **CNAME** cho www:
     - Type: CNAME
     - Name: www
     - Target: `your-service-name.onrender.com`
     - Proxy: OFF (chọn DNS only — gray cloud ⚪, không orange)
   - **(Optional) CNAME cho apex:**
     - Type: CNAME
     - Name: @
     - Target: `your-service-name.onrender.com`
     - Proxy: OFF (DNS only)
   - Click **Save** và chờ propagate

---

## Bước 3: Thêm Custom Domain vào Render Service

1. Trên Render → chọn Web Service của bạn → tab **Settings**
2. **Custom Domains** → **Add Custom Domain**
3. Nhập domain:
   - `www.crmhay.cloud` (nếu dùng www)
   - hoặc `crmhay.cloud` (apex — nếu DNS hỗ trợ)
4. Click **Add** → Render sẽ hiển thị trạng thái
5. Click **Verify DNS** (hoặc chờ tự động verify)
6. Khi xác nhận ✓ → Render tự cấp **HTTPS/TLS certificate** (tự động, ~5 phút)

---

## Bước 4: Kiểm tra

- [ ] Mở trình duyệt → `http://www.crmhay.cloud` hoặc `https://crmhay.cloud`
- [ ] Kiểm tra CRM load được, không lỗi
- [ ] Kiểm tra HTTPS (nếu trực tiếp gõ http sẽ redirect sang https)
- [ ] Thử các tính năng: thêm khách hàng, vào Settings → xóa, sửa

### Kết nối nhóm Zalo cho Sale

CRM không thể tự ý thêm thành viên hoặc gửi tin vào nhóm Zalo cá nhân thông qua
Zalo cá nhân. Zalo OA/Open API cũng chỉ hỗ trợ các nghiệp vụ được cấp quyền,
không phải API gửi tuỳ ý vào mọi nhóm cá nhân.

Quy trình được hỗ trợ ổn định:

1. Mở nhóm Zalo cần nhận lead và sao chép link mời/link mở nhóm.
2. Vào **Nhóm Sales Zalo**, dán link vào nhóm tương ứng rồi bấm **Lưu**.
3. Vào hồ sơ khách, chọn nhóm Sales và bấm **Sao chép & mở Zalo**.
4. CRM ghi lịch sử chuyển khách, sao chép nội dung lead và mở đúng link nhóm;
   Sale chỉ cần dán và gửi.

Link nhóm phải có dạng `https://zalo.me/g/...`. Nếu không cấu hình link, CRM
vẫn mở Zalo chung như trước.

---

## Troubleshooting

| Vấn đề | Cách xử lý |
|--------|-----------|
| DNS không resolve | Chờ 24h, hoặc kiểm tra Nameserver đúng, kiểm tra record DNS |
| SSL certificate lỗi | Kiểm tra Cloudflare proxy = DNS only (gray), không orange. Nếu vẫn lỗi khởi động lại domain trên Render. |
| 502 Bad Gateway | Kiểm tra app đang chạy (Render logs), hoặc kết nối database. |
| Render sleep | Gói Free Render tự động sleep sau 15 phút idle. Deploy service luôn mở có phí. |

---

## Switching to New Domain (Sau này)

Khi muốn đổi domain mới (VD: crmhay.vn):

1. **Mua domain mới** (hoặc cấu hình sẵn có)
2. **Render**: Custom Domains → Add `www.crmhay.vn`
3. **DNS mới**: Thêm CNAME/A record trỏ tới Render
4. **Chờ propagate** (5–30 phút)
5. **Render**: Remove domain cũ nếu muốn (tuỳ chọn — để vậy vẫn chạy)
6. **Done** — không cần deploy lại

---

## Next Steps

- [ ] Deploy xong, kiểm tra trên https://www.sslshopper.com/ssl-checker.html để xác nhận certificate
- [ ] Kiểm tra `DATABASE_URL` trỏ tới PostgreSQL bên ngoài và không dùng SQLite production
- [ ] Kiểm tra đăng nhập Admin và tạo tài khoản Sales
- [ ] Tích hợp Facebook API khi sẵn sàng

## Production hardening checklist

- Bắt buộc đặt `CRM_SECRET_KEY` ngẫu nhiên (ít nhất 32 ký tự), chỉ dùng HTTPS và
  không ghi secret/token vào log. Ứng dụng phát `GET /healthz` (liveness) và
  `GET /readyz` (database/migration readiness) cho Render hoặc load balancer.
- Đăng nhập bị giới hạn mặc định 5 lần sai trong 15 phút theo tài khoản + địa chỉ
  IP. Có thể điều chỉnh bằng `CRM_LOGIN_MAX_ATTEMPTS` và
  `CRM_LOGIN_LOCK_MINUTES`; hãy đặt rate limit bổ sung ở CDN/WAF khi chạy nhiều
  worker.
- Khi khởi động, dữ liệu cũ được gán vào organization `default`. Các User,
  Customer, Order, Reminder và Setting mới được lọc theo organization của tài
  khoản; không dùng chung database giữa các khách hàng nếu chưa cấp tài khoản
  riêng cho từng organization.
- Snapshot khách hàng phải nằm trên persistent disk/object storage thông qua
  `CUSTOMER_SNAPSHOT_PATH`. Mỗi lần ghi snapshot dùng thay thế nguyên tử, giữ
  thêm file `.previous`, flush xuống đĩa và đặt quyền hạn chế. Snapshot chỉ là
  bản phục hồi phụ; cần backup PostgreSQL tự động, mã hóa, kiểm tra restore định
  kỳ và giữ nhiều phiên bản ngoài máy chạy ứng dụng.
- Audit log ghi các thay đổi nhạy cảm (tài khoản, phân công, khách hàng, đơn,
  nhắc việc, setting và gửi tin). Hạn chế quyền truy cập database/log và đặt
  chính sách lưu trữ phù hợp với quy định bảo vệ dữ liệu cá nhân.

---

## Tham khảo

- [Render Docs](https://render.com/docs)
- [Cloudflare DNS](https://www.cloudflare.com/learning/dns/)
- [Mắt Bào Support](https://support.matbao.vn)

---

## Bảng giá vốn và hoa hồng

1. Trong Google Sheets, chia sẻ quyền **Người xem – Bất kỳ ai có đường liên kết**.
   CRM chỉ đọc bảng khi Admin bấm đồng bộ; không cần chia sẻ quyền chỉnh sửa hay
   lưu thông tin đăng nhập Google trong CRM.
2. Đăng nhập CRM bằng Admin → **Cài đặt** → nhập link trang tính `GiaVon` có `gid`
   → **Lưu link bảng giá** → **Đồng bộ giá vốn ngay**.
3. Ghép mã ở cột **Nhân viên** của Sheet với tài khoản Sales trong cùng trang Cài
   đặt. Giá được đối chiếu theo mã nhân viên + mã sản phẩm + ĐVT đầy đủ, bao
   gồm quy cách đóng gói (ví dụ `lon 5kg` khác `lon 25kg`).
4. Khi tạo đơn, CRM lưu Sales phụ trách, số tiền đã thu và chụp giá vốn từng dòng.
   Nếu bảng giá thay đổi, đơn đã có snapshot không bị tính lại. Dùng báo cáo hoa
   hồng để theo dõi; Admin có thể nhập số đã thu cho đơn cũ tại phần chi tiết.

Khi đọc ảnh giá vốn, CRM chỉ tự ghép nếu có đúng một dòng trùng mã sản phẩm (nếu
cả hai bên có mã), hoặc trùng chính xác tên sản phẩm khi thiếu mã, và ĐVT/quy cách
đầy đủ trùng khớp. Không tự quy đổi kg/lít/thùng hay các cỡ đóng gói. Dòng khớp
chính xác được chọn sẵn; dòng chưa khớp có gợi ý để người dùng chọn thủ công.
Chọn một dòng ảnh sẽ tự điền giá của dòng đó; nếu không có gợi ý phù hợp, người
dùng nhập giá thủ công theo ĐVT đơn. ĐVT ảnh khác ĐVT đơn không được tự quy đổi;
giá đã chọn vẫn được áp dụng theo lựa chọn của người dùng và phải được kiểm tra
trong bảng xem trước hoa hồng trước khi xác nhận lưu snapshot.
Đơn hàng đã lưu snapshot giá vốn vẫn giữ nguyên để bảo toàn lịch sử; hãy kiểm tra
và cập nhật thủ công các đơn cũ nếu trước đây đã dùng chung giá cho các quy cách
đóng gói khác nhau.

Hoa hồng tự động chỉ tính khi đơn ở trạng thái **Hoàn tất**, tiền đã thu bằng hoặc
lớn hơn tổng thanh toán, đã ghép được Sales và mọi dòng hàng có giá vốn. CRM phân
bổ chiết khấu theo tỷ trọng doanh thu từng dòng, không cộng VAT vào hoa hồng, và
không tính lỗ của dòng hàng thành hoa hồng âm. Nếu thiếu giá vốn, thiếu Sales hoặc
đơn chưa đủ điều kiện, báo cáo nêu rõ trạng thái và không cộng số ước tính.
Admin có thể điều chỉnh hoa hồng cho đơn đủ điều kiện, bắt buộc ghi lý do và có
nhật ký kiểm toán. Sales chỉ xem hoa hồng của các đơn được gắn với tài khoản của
mình; Admin xem tổng hợp trong tổ chức.

Các khoản tiền VND nhập từ web/mobile được chuẩn hóa về đồng nguyên gần nhất
(0,5 đồng trở lên làm tròn lên); số lượng sản phẩm vẫn hỗ trợ phần thập phân.
Để giữ chính xác khi lưu vào các cột tiền hiện tại, mỗi khoản không được vượt
quá 9.007.199.254.740.991 đồng.

## AI Marketing (giai đoạn 1: bản nháp và duyệt nội dung)

Mục **AI Marketing** dành cho Admin, tạo bản nháp tiếng Việt bằng Ollama cục bộ
và gắn bản nháp với các Fanpage đã liên kết trong cùng tổ chức. Cấu hình mặc
định: model `qwen2.5:3b`, endpoint
`http://127.0.0.1:11434/api/generate`. Có thể đổi bằng
`CRM_MARKETING_AI_URL` (chỉ chấp nhận HTTP loopback trên cổng 11434 và đường
dẫn `/api/generate`) và `CRM_MARKETING_AI_MODEL`.

Bản nháp luôn ở trạng thái **Chờ duyệt**. Nút Duyệt chỉ chuyển trạng thái thành
**Đã duyệt · Chưa đăng**; giai đoạn này chưa gọi Facebook Publishing API,
không tự đăng bài và không tạo lịch tự động. AI được nhắc không tự bịa giá,
khuyến mãi, bảo hành hoặc thông số sản phẩm. Nếu Ollama chưa chạy hoặc model
chưa được cài, CRM hiển thị lỗi và không tạo bản nháp giả.

Dữ liệu AI Marketing được lưu trong bảng mới `marketing_content_draft`,
tách theo `organization_id`; `db.create_all()` tạo bảng mới mà không thay đổi
các bảng khách hàng, đơn hàng, Messenger hay dữ liệu hiện có. Các giai đoạn tiếp
theo sẽ bổ sung kho Media hybrid trên Windows, nghiên cứu thị trường có nguồn,
lịch tạo nội dung hằng ngày và xuất bản Facebook sau bước duyệt.


### Thư mục Media trên Windows

Thư mục nguồn Media do người vận hành chỉ định cho máy CRMHAY:

`E:\\HAY DÙNG`

Thêm dòng sau vào file môi trường của CRM trên máy Windows:

```ini
CRM_MARKETING_MEDIA_ROOTS=E:\\HAY DÙNG
```

Giữ nguyên dấu cách trong đường dẫn và khởi động lại CRM sau khi cấu hình. API quản trị `/marketing/media/library` chỉ liệt kê metadata ảnh/video, không cung cấp đường dẫn tuyệt đối hoặc sửa đổi tệp gốc. Nếu thư mục chưa tồn tại hoặc tài khoản chạy CRM không có quyền đọc, danh sách sẽ rỗng. Việc cấu hình trên máy Windows chỉ được thực hiện trong bước deploy có quyền truy cập máy đó.
