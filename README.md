# XưởngVideo

Dây chuyền dựng video kiến thức chạy tại chỗ: **ý tưởng → kịch bản có soát
lại → giọng đọc → hình NASA → phụ đề → video dọc + ngang → trang duyệt**.

Trang web (`127.0.0.1`) có hai việc:

- **Tạo video**: gõ một ý tưởng tiếng Việt, chọn AI viết kịch bản
  (Devin hoặc Codex), xếp việc vào hàng đợi tuần tự.
- **Thư viện / duyệt**: xem video, đọc nguồn từng hình, gửi ghi chú sửa
  (cùng một hàng đợi), duyệt hoặc trả lại. Việc sửa chạy qua backend AI
  chỉ-đọc; worker tự áp và dựng lại.

## Cài và chạy

```bash
git clone https://github.com/hoangPhuc-hub/xuong-video.git
cd xuong-video
uv sync --frozen
uv run xuong serve
```

Mở `http://127.0.0.1:8790`. Khi mọi yêu cầu dưới đây sẵn sàng, thư mục
`videos/` tự tạo cho việc tạo đầu tiên.

Yêu cầu:

- `ffmpeg`/`ffprobe` trên PATH (build kèm `libass` cho phụ đề).
- Tuỳ chọn: file `.ttf` tại `assets/fonts/Arial Bold.ttf` cho số thứ tự
  trên ảnh lưới (người dùng tự cung cấp, không đi kèm repo; thiếu thì
  OpenCV đánh số thay).
- Backend AI đăng nhập qua CLI chính thức của từng hãng
  (`devin auth login` / `codex login`) — tài khoản không chia sẻ qua repo.
- Hệ điều hành: đã chạy trên macOS; Linux/Windows chưa chứng nhận
  (nhóm tiến trình POSIX).

## Phiên Devin ghim trong worktree

Mọi lời gọi Devin (trang web và `xuong write/factcheck`) luôn resume đúng
**một** phiên đã ghim trong một Git worktree liên kết — Xưởng không tự tạo
phiên, không đổi phiên, không mở song song. Thiếu phiên, pin cũ, nhiều ứng
viên hoặc phiên đang bận đều dừng ngay với lỗi, không gửi prompt.

- Tạo một worktree riêng (`git worktree add <đường-dẫn> -b <nhánh>`) và mở
  một phiên Devin đã có tại gốc đó; xem phiên hiện có bằng
  `devin list --format json` (chỉ đọc) chạy trong gốc worktree.
- Nếu gốc repo đồng thời là thư mục dự án media thì mặc định dùng chính nó;
  khi worktree nằm chỗ khác, đặt đường dẫn tuyệt đối ở `[llm] devin_worktree`
  trong `config.toml` cục bộ (không commit đường dẫn máy cá nhân).
- Lần đầu có đúng một phiên ứng viên, Xưởng tự ghi pin
  `.xuong-devin-session` (chỉ một ID, file cục bộ đã gitignore, không bao giờ
  ghi đè). Có từ hai phiên trở lên: chọn tay một ID đã có và ghi vào pin —
  Xưởng không tự chọn.
- Đổi worktree hay phiên: sửa pin tới một ID đang tồn tại; pin cũ không còn
  phiên sẽ bị từ chối thay vì đổi ngầm. Khoá trên pin chỉ xếp hàng các lời
  gọi do chính Xưởng phát ra — nó không khoá những phiên Devin Desktop/CLI
  khác của bạn. Không có chuyển backend tự động — lỗi phiên giữ nguyên lỗi,
  dùng Codex là lựa chọn của bạn.

## Nguồn dữ liệu

- Hình/clip: thư viện NASA (`images-api.nasa.gov`); ghim trực tiếp NASA
  SVS cho video đã có qua `visual_clips`.
- Giọng: edge-tts `vi-VN-NamMinhNeural`.
- Nhạc: file trong `assets/music/` (người dùng tự cung cấp hoặc bản Kevin
  MacLeod CC BY 4.0 đã khai báo). Không tải nhạc theo prompt.

## Kiểm thử

```bash
uv run pytest
```

## Trang giới thiệu

`docs/` là trang tĩnh read-only cho GitHub Pages — xem `docs/index.html`
và ảnh chụp giao diện `docs/studio.png`.
