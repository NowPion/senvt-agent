import MarkdownIt from 'markdown-it';

// Assistant output may include text from untrusted hosts. No raw HTML or automatic network loads.
const markdown = new MarkdownIt({ html: false, breaks: true, linkify: true });
markdown.validateLink = url => /^https?:\/\//i.test(url);
markdown.renderer.rules.image = (tokens, index, options, env, renderer) => {
  const label = renderer.renderInlineAsText(tokens[index].children ?? [], options, env);
  return markdown.utils.escapeHtml(label);
};
markdown.renderer.rules.link_open = (tokens, index, options, _env, renderer) => {
  tokens[index].attrSet('target', '_blank');
  tokens[index].attrSet('rel', 'noopener noreferrer');
  return renderer.renderToken(tokens, index, options);
};
markdown.renderer.rules.table_open = () => '<div class="table-scroll" tabindex="0" role="region" aria-label="数据表格"><table>';
markdown.renderer.rules.table_close = () => '</table></div>';

export function renderReply(content: string) {
  return markdown.render(content);
}
