# CRMHAY AI Creative Engine — Windows Agent (0 USD API)

## Kiến trúc

Khi CRMHAY chạy trên cloud, Ollama và ComfyUI không thể được gọi bằng địa chỉ 127.0.0.1 từ máy chủ cloud. Vì vậy Windows Agent chạy trên PC của người dùng và chủ động kết nối ra CRMHAY qua HTTPS; không mở cổng inbound trên router/firewall.

Luồng xử lý:
1. Quản trị viên vào CRMHAY → AI Marketing → Windows AI Agent.
2. Bấm **Cấp / đổi khóa Agent**. Khóa chỉ hiển thị một lần. Cấp khóa mới thu hồi khóa cũ.
3. Lưu khóa vào biến môi trường `CRM_AGENT_TOKEN` trên máy Windows.
4. Cài Ollama với model `qwen2.5:3b`, cài ComfyUI và checkpoint SD 1.5.
5. Khi tạo bản nháp, chọn ảnh sản phẩm/mẫu sơn trong thư viện media nếu muốn dùng làm ảnh tham chiếu. Khi giao tác vụ Agent, CRM tự chọn ảnh đầu tiên trong manifest có định dạng hình ảnh.
6. Chạy `scripts/windows_creative_agent.py`. Agent poll CRM theo HTTPS, nhận tác vụ, tự viết prompt tiếng Việt bằng Ollama, tải ảnh tham chiếu qua API xác thực nếu có, tải ảnh vào ComfyUI và chạy img2img mức biến đổi thấp. Nếu không có ảnh tham chiếu, Agent chạy txt2img như trước.
7. Agent giữ bản sao cục bộ và gửi ảnh về CRM. CRM lưu ảnh trong `AI_GENERATED/` của media root đã cấu hình. Tác vụ và kết quả hiển thị trong bảng trạng thái Agent.

## Cấu hình Windows

Yêu cầu:
- Windows 10/11, Python 3.10+.
- Ollama đang chạy tại `http://127.0.0.1:11434`, đã tải model `qwen2.5:3b`.
- ComfyUI đang chạy tại `http://127.0.0.1:8188`.
- Checkpoint Stable Diffusion 1.5 tương thích, mặc định `v1-5-pruned-emaonly-fp16.safetensors`.
- RAM 16 GB / VRAM 4 GB: bắt đầu với 512×512, batch 1, 15–20 bước. Không chọn 640 nếu thiếu VRAM.

Mở PowerShell trong thư mục repo và chạy:

```powershell
$env:CRM_AGENT_URL = "https://www.crmhay.cloud"
$env:CRM_AGENT_TOKEN = Read-Host "Dán khóa Agent vừa cấp"
$env:CRM_AGENT_OLLAMA_URL = "http://127.0.0.1:11434"
$env:CRM_AGENT_OLLAMA_MODEL = "qwen2.5:3b"
$env:CRM_AGENT_COMFY_URL = "http://127.0.0.1:8188"
$env:CRM_AGENT_CHECKPOINT = "v1-5-pruned-emaonly-fp16.safetensors"
$env:CRM_AGENT_OUTPUT_DIR = "E:\HAY DÙNG\AI_GENERATED"
python scripts\windows_creative_agent.py
```

Không ghi khóa vào Git, file cấu hình dùng chung, ảnh chụp màn hình hoặc tin nhắn công khai. Đóng cửa sổ PowerShell sẽ dừng Agent; chạy lại các lệnh trên để khởi động lại. Không chạy nhiều bản Agent cùng lúc.

## Vận hành

- Chỉ bản nháp CRM đang ở trạng thái `pending_review` mới được đưa vào hàng đợi.
- Agent chỉ nhận tác vụ tạo ảnh có cấu trúc cố định; không nhận lệnh shell, workflow tùy ý hoặc đường dẫn tệp từ CRM. Ảnh tham chiếu được CRM đọc từ manifest của bản nháp, kiểm tra nằm trong media root và gửi qua endpoint yêu cầu bearer token.
- Khi có ảnh tham chiếu, workflow dùng img2img với denoise 0.35 để cố gắng giữ bố cục/chất liệu. Đây không phải cam kết giữ nguyên tuyệt đối màu sắc, logo, nhãn hoặc bao bì; cần kiểm tra kết quả trước khi sử dụng.
- CRM chỉ nhận PNG/JPEG tối đa 5 MB.
- Agent giữ bản sao cục bộ; CRM lưu ảnh trả về trong thư viện media.
- Nếu Agent tắt, tác vụ vẫn ở trạng thái `queued` và sẽ được nhận khi Agent chạy lại.
- Nếu tác vụ thất bại, kiểm tra log trong cửa sổ PowerShell, Ollama và ComfyUI.
- Không tự duyệt, không tự đăng Facebook/TikTok. Người dùng vẫn kiểm tra ảnh và duyệt nội dung thủ công.

## Bảo mật và giới hạn hiện tại

- Agent chỉ kết nối Ollama/ComfyUI qua loopback trên PC và CRM qua HTTPS.
- Token được lưu dưới dạng SHA-256 trên CRM; token gốc chỉ hiển thị lúc cấp.
- Cấp token mới thu hồi token cũ. Nếu nghi ngờ lộ token, cấp lại ngay.
- API nhận ảnh có giới hạn kích thước; CRM kiểm tra chữ ký PNG/JPEG.
- Cần cấu hình media root trên máy chủ CRM để ảnh gửi về được lưu.
- Chưa có cơ chế tự cài đặt model, tự tải checkpoint hoặc tự khởi động Agent sau khi Windows đăng nhập.
- Img2img có thể làm thay đổi chi tiết sản phẩm, đặc biệt logo, chữ, màu và bao bì. Không dùng kết quả làm ảnh xác nhận sản phẩm nếu chưa đối chiếu với ảnh gốc.
- Chưa xác nhận hiệu năng thực tế trên PC cho tới khi chạy thử Ollama/ComfyUI và hoàn thành tác vụ đầu tiên.

## Lịch sử ComfyUI local cũ

Các route ComfyUI trực tiếp trong CRM chỉ dùng khi CRM và ComfyUI chạy trên cùng máy. Với CRMHAY cloud và PC Windows cá nhân, hãy dùng Windows Agent ở trên thay vì phần kết nối ComfyUI trực tiếp.
