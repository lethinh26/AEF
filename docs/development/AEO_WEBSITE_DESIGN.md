# AEO — Thiết kế website giới thiệu và tài liệu

Ngày chốt thiết kế: 15/12/2026. Phạm vi: website công khai, độc lập với ứng dụng Control Center.

## Mục tiêu và đối tượng

- Giúp người mới hiểu AEO qua ví dụ xây dựng và duy trì phần mềm, không đòi hỏi kiến thức lập trình.
- Cho thấy một cá nhân có thể hướng tới việc tạo SaaS như thế nào và một doanh nghiệp có thể điều phối nhiều dự án phần mềm ra sao.
- Đưa kỹ sư, CTO và người nghiên cứu đến đúng tài liệu kiến trúc, hướng dẫn hoặc bằng chứng mà họ cần.
- Phân biệt AEO (Autonomous Engineering Organization) với AEF (AI Engineering Factory), năng lực sản xuất bên trong AEO.
- Thể hiện quyền của con người trong việc đặt mục tiêu, giới hạn phạm vi, phê duyệt và thu hồi quyền tự chủ.
- Chỉ nói về phát triển phần mềm. Website không phải ERP, bảng điều khiển hệ thống thật hay nơi thực thi nhiệm vụ AI.

## Câu chuyện sản phẩm

AEO hướng tới việc theo đuổi mục tiêu kỹ thuật lâu dài. Hệ thống quan sát, phân tích và chọn việc đáng làm trong giới hạn được giao. AEF chuyển yêu cầu thành phần mềm. Việc kiểm chứng độc lập và theo dõi kết quả giúp đánh giá thay đổi có thực sự đạt mục tiêu hay không. Chỉ coi một cách làm là năng lực tái sử dụng khi có bằng chứng.

**Hiện trạng khi triển khai:** [GitHub Shadow Observer](../adr/0007-read-only-github-shadow-observer.md) là phần đầu của V0. AEO đọc dữ liệu GitHub, [gom các lần CI thất bại](../adr/0008-deterministic-ci-opportunity-seeding.md) và đề xuất để con người xem xét. Tự sửa mã, tạo SaaS và tự cải thiện là mục tiêu, chưa phải chức năng đang chạy.

**Xem trước:** mở [trang giới thiệu](../site/index.html) hoặc [cẩm nang](../site/guide.html) trực tiếp. Để kiểm tra qua HTTP, chạy `python -m http.server 8080 --bind 127.0.0.1 --directory docs/site` từ gốc repo. Nội dung dùng HTML tĩnh và các mục có thể mở bằng bàn phím. SVG gốc với hiệu ứng CSS thay cho video nền để giữ nhẹ trang, không phụ thuộc quyền sử dụng video ngoài và hỗ trợ giảm chuyển động.

## Điều hướng và đường đọc

Logo AEO trở về Home. Sáu mục dưới đây là nhóm nội dung, không bắt buộc mỗi chủ đề phải là một trang riêng.

| Mục | Nội dung |
| --- | --- |
| Vision | Vì sao cần AEO, triết lý và tầm nhìn 5–10 năm, không cam kết thời hạn |
| How it works | Mục tiêu, mô hình hệ thống, quyết định, nhiệm vụ, kiểm chứng, tiến hóa và quyền giám sát |
| Factory | Từ ý tưởng đến đặc tả, kiến trúc, agent, dây chuyền sản xuất, năng lực tái sử dụng và kiểm soát chất lượng |
| Solutions | Tình huống cho cá nhân, founder, developer, công ty phần mềm và doanh nghiệp |
| Roadmap | Foundation → Shadow Brain → Bounded Autonomy → Capability Evolution → Autonomous Organization |
| Documentation | Bắt đầu, khái niệm, kiến trúc, AEF, quyết định, agent và model, quản trị, nghiên cứu, triển khai, API, ví dụ, thuật ngữ và nguồn |

Người mới đi từ Home đến Solutions và một ví dụ. Người phụ trách kỹ thuật đi từ How it works đến Governance và Roadmap. Developer có thể vào thẳng Documentation để cài đặt hoặc đối chiếu API. Biên tập từ [hồ sơ kiến trúc](../../architechture/docs/README.md), không công bố nguyên thư mục nguồn.

## Trang chủ: nhà máy số dần thành hình

**Beyond AI Coding. Towards Autonomous Engineering.**

Kiến tạo một tổ chức kỹ thuật tự chủ có khả năng nhận thức, quyết định, sản xuất và tiến hóa.

Hai lối vào: **Explore AEO** dẫn tới sơ đồ tổ chức; **Read documentation** mở kho tài liệu. Hình ảnh nhà máy diễn tả cách các năng lực phối hợp, không phải dữ liệu vận hành trực tiếp.

| Cảnh | Người đọc nhìn thấy gì? |
| --- | --- |
| 01 · The Vision | Các đường bản vẽ trên nền tối dần dựng thành công trình kỹ thuật toàn màn hình. |
| 02 · The Shift | Dòng thời gian từ trợ lý viết code đến tổ chức chịu trách nhiệm với mục tiêu dài hạn. |
| 03 · The Organization | Chọn một khu vực để tìm hiểu quan sát, phân tích, quyết định, sản xuất, kiểm chứng hoặc tiến hóa. Quản trị bao trùm cả sáu. |
| 04 · The Factory | Đi vào khu AEF, theo dõi một yêu cầu từ đặc tả đến bàn giao để kiểm chứng độc lập. |
| 05 · The Intelligence | Lần theo bằng chứng dẫn tới một đề xuất hoặc quyết định chưa hành động. |
| 06 · The Evolution | Theo dõi cách một bài học được thử lại trên dự án khác trước khi tái sử dụng. |
| 07 · For Everyone | Đối chiếu tình huống của người tạo SaaS đầu tiên và đội quản lý nhiều dự án. |
| 08 · The Journey | Đặt mốc hiện tại cạnh các năng lực dự kiến và điều kiện để tiến lên. |
| 09 · Explore Further | Chọn đường đọc theo nhu cầu: bắt đầu, nghiên cứu kiến trúc hoặc xem hướng dẫn kỹ thuật. |

Phong cách WhoDev: chữ lớn, nhiều khoảng thở, xen kẽ nền sáng tối, chuyển động theo nhịp cuộn. Be Vietnam Pro cho tiêu đề, Geist Mono cho nhãn kỹ thuật. Màu cobalt `#1F45FE`, cyan `#09D4F4`, midnight `#080C14`, porcelain `#F7F8FA`. Không dùng robot, não phát sáng hay số liệu thành tích giả.

## Nhật ký quyết định

| Đã chọn | Phương án khác | Lý do |
| --- | --- | --- |
| AEO là sản phẩm, AEF là năng lực sản xuất | Chỉ định vị là nhà máy tạo SaaS | AEO còn chọn việc, kiểm chứng và theo dõi kết quả sau bàn giao. |
| Chỉ điều phối phát triển phần mềm | Điều phối mọi phòng ban | Giữ rõ trách nhiệm kỹ thuật và phạm vi quyền hạn. |
| Trang giới thiệu kiểu WhoDev và tài liệu theo đường đọc kiểu DX-OS | Chỉ có tài liệu hoặc toàn bộ trang là mô phỏng | Người mới hiểu tầm nhìn, kỹ sư tra cứu trực tiếp. |
| Nhà máy số với ba tương tác trọng tâm: sơ đồ AEO, dây chuyền AEF, dòng thời gian | Mô phỏng toàn trang | Kể được quá trình hình thành tổ chức mà không bắt người đọc xem hết hiệu ứng. |
| HTML tĩnh trên GitHub Pages | Gắn vào Control Center | Đọc được khi API, worker và cơ sở dữ liệu không hoạt động. |

## Giả định, rủi ro và điều kiện nghiệm thu

- **Ngôn ngữ và quy mô:** tiếng Việt, giữ thuật ngữ kỹ thuật tiếng Anh; phục vụ cộng đồng công khai, chưa dự báo lưu lượng cụ thể.
- **Hiệu năng và khả dụng:** mục tiêu nội dung chính xuất hiện dưới 2,5 giây trong điều kiện thử được ghi nhận. Video không chặn nội dung; dùng ảnh tĩnh trên mobile, khi giảm chuyển động hoặc tải video thất bại.
- **Khả năng tiếp cận:** kiểm tra desktop, tablet, mobile, bàn phím và độ tương phản. Ba tương tác phải có nội dung tương đương dạng văn bản. Không phụ thuộc hiệu ứng cuộn để đọc hoặc điều hướng.
- **Tính trung thực:** gắn nhãn “Đã triển khai”, “Lộ trình” hoặc “Mô phỏng” ngay tại nội dung tương ứng. Kiểm tra hướng dẫn và API với mã nguồn trước khi xuất bản.
- **Bảo trì:** đội phát triển cập nhật qua Git và [quy trình PR](../adr/0006-protected-main-and-delivery-pipeline.md). Mục tiêu là tự động xuất bản sau khi merge. Kiểm tra liên kết, tài nguyên và tải lại trang con dưới đường dẫn dự kiến `/AEF/`.
- **Trước khi công khai:** xác nhận quyền GitHub Pages, quyền sử dụng hình ảnh và phạm vi nội dung được phép công bố. Chỉ đưa tệp website đã duyệt vào bản phát hành; loại trừ thông tin nội bộ, bí mật và dữ liệu thật của khách hàng.
