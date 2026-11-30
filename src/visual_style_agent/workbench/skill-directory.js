// The caller supplies its authenticated reader and, where available, a Markdown renderer.
async function mountSkillDirectory(host, read, renderMarkdown) {
  const label = document.createElement('label');
  label.textContent = '目录文件 ';
  const select = document.createElement('select');
  select.style.maxWidth = '100%';
  label.append(select);
  const content = document.createElement('div');
  content.className = 'skill-text';
  host.replaceChildren(label, content);
  let version = 0;
  async function show(name) {
    const current = ++version;
    try {
      const result = await read(name);
      if (current !== version) return;
      if (!select.length) {
        for (const file of result.files) select.add(new Option(file, file));
      }
      if (result.image) {
        const img = document.createElement('img');
        img.alt = name;
        img.style.maxWidth = '100%';
        const [type, encoded] = result.image.split(',');
        const bytes = Uint8Array.from(atob(encoded), char => char.charCodeAt(0));
        const url = URL.createObjectURL(new Blob([bytes], {type:type.slice(5,-7)}));
        img.onload = img.onerror = () => URL.revokeObjectURL(url);
        img.src = url;
        content.replaceChildren(img);
      } else if (renderMarkdown && name.endsWith('.md')) {
        content.innerHTML = renderMarkdown(result.markdown);
      } else {
        const pre = document.createElement('pre');
        pre.style.whiteSpace = 'pre-wrap';
        pre.style.overflowWrap = 'anywhere';
        pre.textContent = result.markdown;
        content.replaceChildren(pre);
      }
    } catch (error) {
      if (version === current) content.textContent = error.message || '暂时无法读取该文件';
    }
  }
  select.onchange = () => show(select.value);
  await show('SKILL.md');
}
