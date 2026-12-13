const formatter = new Intl.DateTimeFormat('zh-CN', {
  month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
});
export function localTime(value: string) {
  const ms = Date.parse(value);
  return Number.isFinite(ms) ? formatter.format(ms) : '时间未知';
}
