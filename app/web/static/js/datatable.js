// Search, sort and paging for long tables, with DataTables (vendor/datatables).
//
// Pages build their <tr> elements as before and hand them to setRows() instead
// of appending them to the <tbody>. Refreshes keep the reader's page, search
// and sort. If the library did not load, rows render as a plain table.
//
// Sorting by a value other than the cell text (a timestamp, a byte count): set
// it with sortKey() on every row of that column. DataTables picks the
// data-order attributes up from the first row it sees, so the table is only
// initialised once it has rows.

/** Give a cell a machine-sortable value (ISO time, bytes, id). Null sorts first. */
export function sortKey(td, value) {
  td.dataset.order = value === null || value === undefined ? "" : String(value);
  return td;
}

function columnCount(table) {
  const row = table.tHead && table.tHead.rows[0];
  return row ? row.cells.length : 1;
}

function emptyRow(table, text) {
  const tr = document.createElement("tr");
  const td = document.createElement("td");
  td.colSpan = columnCount(table);
  td.className = "text-body-secondary";
  td.textContent = text;
  tr.append(td);
  return tr;
}

/**
 * Wrap a <table>. Header cells with class "no-sort" (action buttons) are
 * neither sortable nor searched.
 *
 * @param {HTMLTableElement} table
 * @param {{emptyText?: string, order?: Array, pageLength?: number}} options
 * @returns {{setRows: (rows: HTMLTableRowElement[], opts?: {resetPaging?: boolean}) => void}}
 */
export function dataTable(table, { emptyText = "Nothing to show.", order = [], pageLength = 25 } = {}) {
  const body = table.tBodies[0];
  let api = null;

  function plain(rows) {
    body.replaceChildren(...(rows.length ? rows : [emptyRow(table, emptyText)]));
  }

  function setRows(rows, { resetPaging = false } = {}) {
    const DataTable = window.DataTable;
    if (!DataTable) {
      plain(rows);
      return;
    }
    if (!api) {
      if (!rows.length) {
        plain(rows);
        return;
      }
      body.replaceChildren(...rows);
      api = new DataTable(table, {
        autoWidth: false,
        pageLength,
        lengthMenu: [10, 25, 50, 100],
        order,
        language: { emptyTable: emptyText, zeroRecords: "No matching rows." },
        columnDefs: [{ targets: ".no-sort", orderable: false, searchable: false }],
      });
      return;
    }
    api.clear();
    api.rows.add(rows);
    api.draw(resetPaging);
  }

  return { setRows };
}
