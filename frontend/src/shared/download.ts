export function downloadText(filename: string, parts: string[], type = 'text/plain') {
  const link = document.createElement('a');
  link.download = filename;
  const url = URL.createObjectURL(new Blob(parts, { type: `${type};charset=utf-8` }));
  try {
    link.href = url;
    link.click();
  } finally {
    // Allow the browser to start reading before releasing this download's URL.
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
}
