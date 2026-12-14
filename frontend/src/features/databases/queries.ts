export interface TableSelection { schema_name: string; table: string }
export interface TableInfo {
  columns: { name: string; type: string; restricted: boolean }[];
  indexes: { name: string; unique: boolean; columns: string[] }[];
  primary_key: string[];
}
export const operators = {
  eq: '等于', ne: '不等于', contains: '包含', gt: '大于', lt: '小于', ge: '大于等于', le: '小于等于',
  null: '为空', not_null: '不为空',
};
export interface Pattern extends TableSelection {
  columns: string[];
  order: string | null;
  descending: boolean;
  field: string;
  op: keyof typeof operators;
}
export interface DatabaseQuery extends Omit<Pattern, 'field' | 'op'> {
  condition: { field: string; op: keyof typeof operators; value: string } | null;
  offset: number;
  limit: number;
  explain: boolean;
}
export interface QueryPage {
  rows: (string | null)[][];
  more: boolean;
  statement: string;
  plan: string[];
  truncated: boolean;
}

export function toCSV(headers: string[], rows: QueryPage['rows']) {
  function quote(value: string | null) {
    const cell = value ?? '';
    const prefix = /^\s*[=+@\-]/.test(cell) ? "'" : '';
    return `"${prefix}${cell.replaceAll('"', '""')}"`;
  }
  return [headers, ...rows].map(row => row.map(quote).join(',')).join('\r\n');
}

export function collection(id: string, favorite: boolean) {
  const key = `senvt.query.${favorite ? 'favorites' : 'history'}.${id}`;
  const storage = () => favorite ? localStorage : sessionStorage;
  function load(): Pattern[] {
    try {
      const data = JSON.parse(storage().getItem(key) ?? '[]');
      return Array.isArray(data) ? data.filter(item => item && Array.isArray(item.columns) && typeof item.table === 'string'
        && typeof item.schema_name === 'string' && Object.hasOwn(operators, item.op)).slice(0, 12) : [];
    } catch { return []; }
  }
  return {
    load,
    store(items: Pattern[]) {
      try {
        if (items.length) storage().setItem(key, JSON.stringify(items));
        else storage().removeItem(key);
        return true;
      } catch { return false; }
    },
  };
}
