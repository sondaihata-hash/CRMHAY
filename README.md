# CRMHAY - CRM quản lý lead và bán hàng

Ứng dụng CRM cho đội Sales: quản lý lead, phân công khách hàng, nhắc việc,
đơn hàng và đồng bộ hội thoại Facebook.

Yêu cầu:
- Python 3.11+
- PostgreSQL cho môi trường production
- Redis nếu chạy đồng bộ Facebook bằng worker Celery

Cài đặt và chạy:

```bash
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
python app.py
```

Mở trình duyệt `http://127.0.0.1:5000`

Ghi chú:
## Chạy test

```bash
pytest -q
```

## Production

Không dùng SQLite hoặc `dev-secret` cho môi trường public. Xem
[README_DEPLOY.md](README_DEPLOY.md) để cấu hình PostgreSQL, secret, backup,
worker và health check.

## Mobile

Mã nguồn Capacitor nằm trong thư mục `../crmhay-mobile` khi checkout theo cấu
trúc workspace hiện tại. Quy trình build Android được mô tả trong
[APP_MOBILE_SETUP.md](APP_MOBILE_SETUP.md).


## AI Creative Engine (không dùng API trả phí)

Xem [hướng dẫn cài đặt ComfyUI local và nhập media](docs/AI_CREATIVE_ENGINE.md).
AI Creative Engine chạy ComfyUI trên cùng máy với CRMHAY, hỗ trợ tạo ảnh/video
theo workflow API, kiểm tra đầu ra và nhập thủ công vào thư viện media. Mọi nội
dung vẫn phải qua bước duyệt của quản trị viên trước khi xuất bản.


## Windows AI Creative Agent (tự khởi động)

Sau khi CRM cấp khóa Agent trong trang Marketing, trên máy Windows đã checkout repo:
1. Cập nhật mã nguồn mới nhất: `git pull`.
2. Đảm bảo Ollama đang chạy với model `qwen2.5:3b`, ComfyUI đang chạy tại `127.0.0.1:8188` và checkpoint SD1.5 đã có.
3. Mở PowerShell tại thư mục repo và chạy:
   `powershell -ExecutionPolicy Bypass -File .\scripts\install_windows_creative_agent.ps1`
4. Nhập khóa Agent khi được hỏi. Script lưu khóa bằng Windows DPAPI theo tài khoản hiện tại và tạo Scheduled Task chạy Agent mỗi lần đăng nhập Windows.

Gỡ tự khởi động:
`Unregister-ScheduledTask -TaskName "CRMHAY Windows AI Creative Agent" -Confirm:$false`

Agent chỉ kết nối CRM qua HTTPS và dịch vụ Ollama/ComfyUI qua loopback; không mở cổng inbound. Không chia sẻ khóa Agent. Nếu đổi khóa trong CRM, chạy lại installer với khóa mới.
