(() => {
  const button = document.getElementById('copy-order-image');
  const orderDocument = document.getElementById('order-document-image');
  const status = document.getElementById('copy-order-image-status');

  if (!button || !orderDocument || !status) return;

  async function renderOrderImage() {
    if (typeof html2canvas !== 'function') {
      throw new Error('Không tải được công cụ tạo ảnh đơn hàng.');
    }
    if (document.fonts && document.fonts.ready) await document.fonts.ready;

    const scale = Math.min(Math.max(window.devicePixelRatio || 1, 1), 2);
    const canvas = await html2canvas(orderDocument, {
      backgroundColor: '#fff',
      scale,
      allowTaint: false,
      useCORS: false,
      logging: false,
      onclone: (clonedDocument) => {
        const captureStyles = clonedDocument.createElement('style');
        captureStyles.textContent = [
          'html, body { background: #fff !important; background-image: none !important; }',
          'body::before, body::after { content: none !important; display: none !important; background: none !important; }',
          '#order-document-image, #order-document-image * { background-image: none !important; box-shadow: none !important; }',
          '#order-document-image { background: #fff !important; }',
        ].join('\n');
        clonedDocument.head.appendChild(captureStyles);
      },
    });

    return await new Promise((resolve, reject) => {
      canvas.toBlob((blob) => {
        if (blob) resolve(blob);
        else reject(new Error('Không thể xuất ảnh PNG.'));
      }, 'image/png');
    });
  }

  function downloadImage(blob) {
    const imageUrl = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = imageUrl;
    link.download = 'don-hang.png';
    link.click();
    window.setTimeout(() => URL.revokeObjectURL(imageUrl), 1000);
  }

  button.addEventListener('click', async () => {
    button.disabled = true;
    status.hidden = false;
    status.textContent = 'Đang tạo ảnh đơn hàng...';

    try {
      const image = await renderOrderImage();
      if (
        window.isSecureContext
        && navigator.clipboard
        && typeof navigator.clipboard.write === 'function'
        && typeof ClipboardItem !== 'undefined'
      ) {
        try {
          await navigator.clipboard.write([
            new ClipboardItem({ 'image/png': image }),
          ]);
          status.textContent = 'Đã sao chép ảnh đơn hàng. Bạn có thể dán vào tin nhắn.';
        } catch (error) {
          downloadImage(image);
          status.textContent = `Không ghi được vào clipboard (${error.message}); đã tải ảnh PNG xuống.`;
        }
      } else {
        downloadImage(image);
        status.textContent = 'Trình duyệt chưa hỗ trợ sao chép ảnh; đã tải ảnh PNG xuống.';
      }
    } catch (error) {
      status.textContent = `Không sao chép được ảnh đơn hàng: ${error.message}`;
    } finally {
      button.disabled = false;
    }
  });
})();
