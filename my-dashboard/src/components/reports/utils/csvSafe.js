// SEC-032: CSV formula-injection guard. Excel and Google Sheets execute a cell
// that starts with = + - @ (or a tab/CR that hides one) as a formula, so a
// user-controlled value like `=HYPERLINK(...)` in an exported CSV becomes live.
// Prefix a single quote so the spreadsheet keeps it as text. Mirrors the
// backend's utils/xlsx_safe.py guard (strings only - a real number such as
// -12.5 cannot carry a formula, and quoting it would break numeric columns).
// Use for EVERY cell a CSV exporter writes.
export const csvSafeCell = (value) => {
  if (value == null) return '';
  if (typeof value !== 'string') return String(value);
  if (/^[\t\r]/.test(value) || /^[=+\-@]/.test(value.trim())) {
    return `'${value}`;
  }
  return value;
};

export default csvSafeCell;
