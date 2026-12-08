export type BrowserAttachmentPayload = {
  filename: string;
  fileType: string;
  contentBase64: string;
};

function readFileAsBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      if (typeof reader.result !== "string") {
        reject(new Error(`無法讀取檔案 ${file.name}`));
        return;
      }
      const commaIndex = reader.result.indexOf(",");
      const encoded = commaIndex >= 0 ? reader.result.slice(commaIndex + 1) : reader.result;
      if (!encoded) {
        reject(new Error(`檔案內容為空：${file.name}`));
        return;
      }
      resolve(encoded);
    };
    reader.onerror = () => reject(new Error(`無法讀取檔案 ${file.name}`));
    reader.onabort = () => reject(new Error(`讀取檔案已中斷：${file.name}`));
    reader.readAsDataURL(file);
  });
}

export async function readBrowserAttachments(
  files: readonly File[],
): Promise<BrowserAttachmentPayload[]> {
  return Promise.all(
    files.map(async (file) => ({
      filename: file.name,
      fileType: file.type || "application/octet-stream",
      contentBase64: await readFileAsBase64(file),
    })),
  );
}
