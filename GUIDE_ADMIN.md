# Hướng dẫn sử dụng CRM HAY cho Admin

## 1. Đăng nhập Admin

### Thông tin đăng nhập
- URL: https://crmhay.cloud/login
- Username: được set trong biến môi trường `CRM_ADMIN_USERNAME`
- Password: được set trong biến môi trường `CRM_ADMIN_PASSWORD`

> **Lưu ý**: Thay đổi mật khẩu ngay sau lần đăng nhập đầu tiên

---

## 2. Quản lý Tài khoản Sales

### Vào mục Tài khoản Sales
- Menu chính → Tài khoản Sales

### Tạo tài khoản Sales mới
1. Bấm "Tạo tài khoản mới"
2. Nhập tên hiển thị của Sales, tên đăng nhập (không dấu, chữ thường) và mật khẩu tạm thời (tối thiểu 8 ký tự)
3. Bấm "Tạo Sales"
4. Ghi lại tên đăng nhập và mật khẩu để cấp cho Sales

### Chỉnh sửa tài khoản hoặc đặt lại mật khẩu
1. Chọn "Sửa tài khoản" tại dòng Sales cần cập nhật.
2. Có thể sửa tên hiển thị, tên đăng nhập và trạng thái hoạt động.
3. Để đặt lại mật khẩu, nhập mật khẩu mới và xác nhận lại; mật khẩu cần tối thiểu 12 ký tự. Để trống cả hai ô nếu không đổi mật khẩu.
4. Bấm "Lưu thay đổi". Gửi mật khẩu mới cho Sales qua kênh riêng; hệ thống không ghi mật khẩu vào nhật ký quản trị.

### Luân phiên Sales nhận khách Hà Nội
- Trong mục "Tài khoản Sales", chọn từ 2 Sales đang hoạt động trở lên ở phần "Luân phiên Sales nhận khách Hà Nội".
- Mỗi ngày theo giờ Việt Nam, khách Facebook mới có thông tin vị trí Hà Nội được giao cho một Sales; ngày kế tiếp chuyển sang Sales tiếp theo trong danh sách.
- Khách đã có trong CRM không bị chuyển. Khách thiếu vị trí Hà Nội tiếp tục theo cấu hình Sales của Page.
- Có thể lưu lại nhóm để cập nhật hoặc tắt luân phiên; nếu thay đổi nhóm sau khi ngày hiện tại đã được phân công, nhóm mới bắt đầu từ ngày kế tiếp.

### Khóa/Mở khóa tài khoản
1. Tìm sales trong danh sách
2. Bấm "Khóa" nếu sales nghỉ việc
3. Bấm "Mở khóa" khi sales quay lại

### Xóa tài khoản
- Khóa tài khoản thay vì xóa (giữ dữ liệu lịch sử)

---

## 3. Quản lý Khách hàng

### Xem danh sách khách
- Menu → Khách hàng
- Sắp xếp theo:
  - **Mới nhất**: khách được cập nhật gần đây nhất trước
  - **Theo ngày**: khách sắp xếp theo ngày cập nhật lịch sử
  - **Theo page**: nhóm khách hàng theo page/fanpage nguồn

### Thêm khách hàng thủ công
1. Menu → Khách hàng → Thêm khách hàng
2. Nhập thông tin:
   - Họ tên
   - Số điện thoại
   - Email
   - Địa chỉ
   - Lưu ý
   - Page/fanpage nguồn
3. Bấm "Lưu"

### Chỉnh sửa khách hàng
1. Tìm khách trong danh sách
2. Bấm vào hồ sơ khách
3. Sửa thông tin
4. Bấm "Lưu"

### Xác nhận khách hàng
- CRM sẽ tự động loại bỏ các số điện thoại là hotline
- Admin có thể set danh sách hotline trong Settings

---

## 4. Quản lý Đơn hàng

### Xem danh sách đơn hàng
- Menu → Đơn hàng
- Hiển thị tất cả đơn của tất cả sales

### Thêm đơn hàng
1. Tìm khách hàng
2. Vào chi tiết khách
3. Bấm "Thêm đơn hàng"
4. Nhập:
   - Mã đơn
   - Tổng tiền
   - Trạng thái (Mới / Đang xử lý / Hoàn tất / Hủy)
   - Ghi chú
5. Bấm "Lưu"

### Cập nhật trạng thái đơn
1. Mở đơn hàng
2. Thay đổi trạng thái
3. Bấm "Cập nhật"

---

## 5. Quản lý Nhắc việc

### Xem nhắc việc
- Menu → Nhắc việc
- Hiển thị các việc đang chờ và đã hoàn tất

### Admin có thể
- Xem tất cả nhắc việc của toàn team
- Kiểm tra sales nào chưa follow-up
- Đánh dấu hoàn tất theo dõi

---

## 6. Quản lý Nhóm Sales (tùy chọn)

### Dùng khi có nhiều sales
- Menu → Nhóm Sales
- Tạo nhóm để phân loại sales (theo khu vực, sản phẩm, v.v.)

### Tính năng
- Gom khách hàng theo nhóm
- Báo cáo theo nhóm
- Giao việc theo nhóm

---

## 7. Settings (Cài đặt)

### Quản lý danh sách hotline
1. Menu → Settings
2. Vào mục "Hotline cần loại bỏ"
3. Nhập các số hotline (mỗi dòng 1 số)
4. Bấm "Lưu"
5. CRM sẽ tự động loại khách có số hotline khi import Facebook
6. Hội thoại Facebook vẫn được lưu trong Hộp thư; hồ sơ khách hàng chỉ được tạo
   khi đồng bộ tìm thấy số điện thoại của khách. Nếu số đó đã có hồ sơ trong
   workspace, CRM dùng lại hồ sơ hiện có thay vì tạo hồ sơ trùng.
7. Mỗi Page giữ hội thoại và lịch sử tin nhắn riêng; đồng bộ nhiều Page vẫn lưu
   đầy đủ nội dung vào Hộp thư, kể cả khi các Page cùng nhận tin từ một khách.
8. Hộp thư Messenger là tác vụ riêng, tự đồng bộ khi máy chủ khởi động và
   định kỳ mỗi 5 phút; tin nhắn mới được cập nhật tức thời qua webhook Facebook.
   Đồng bộ khách hàng tự chạy lúc 06:00, 12:00 và 18:00 theo giờ Việt Nam.

### Kết nối Zalo (nếu có)
- Thiết lập Zalo OA token (nếu muốn tích hợp OA)
- Lưu ý: PA 1 không dùng OA, chỉ dùng cá nhân

---

## 8. Báo cáo & Thống kê

### Dashboard chính
- Hiển thị:
  - Tổng khách hàng
  - Khách có số điện thoại
  - Tổng đơn hàng
  - Doanh thu tháng này
  - Nguồn khách hàng (biểu đồ)
  - Trạng thái đơn hàng

### Xuất dữ liệu
- Vào **Khách hàng** → **Xuất Facebook/CSV** để tải dữ liệu khách hàng.
- Chỉ tài khoản Admin được phép xuất toàn bộ dữ liệu.
- File xuất phải được lưu trữ an toàn và xóa sau khi sử dụng vì có dữ liệu cá nhân.

---

## 9. Nguyên tắc quản lý tốt

### Ngày đầu
- ✅ Tạo tài khoản cho 2-3 sales để test
- ✅ Đặt danh sách hotline
- ✅ Thêm 10-20 khách test
- ✅ Test flow: khách → CRM → nhắc việc → đơn hàng

### Tuần đầu
- ✅ Cấp tài khoản cho toàn team
- ✅ Import khách hàng từ Facebook nếu có
- ✅ Hướng dẫn sales sử dụng

### Hàng tuần
- ✅ Kiểm tra số liệu dashboard
- ✅ Xem sales nào chưa follow-up
- ✅ Cập nhật hotline list nếu cần
- ✅ Hỗ trợ sales khi có vấn đề

---

## 10. Troubleshooting

### Khách hàng không hiển thị sau import
- Kiểm tra xem có bị loại do hotline không?
- Kiểm tra phone format có đúng không?
- Kiểm tra database có data không?

### Sales không nhìn thấy khách hàng
- Kiểm tra xem admin đã phân công khách cho sales chưa?
- Kiểm tra permission của sales user

### Không thể đăng nhập
- Reset mật khẩu từ env variables
- Kiểm tra database còn sạch không?

---

## Liên hệ hỗ trợ

Nếu có vấn đề:
- Kiểm tra /debug (logs) trên server
- Kiểm tra database connection
- Khởi động lại app nếu cần
