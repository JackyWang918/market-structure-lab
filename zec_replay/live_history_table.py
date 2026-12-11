import streamlit as st


live_history_table = st.components.v2.component(
    "live_history_table",
    html="""<div class="history-scroll" tabindex="0" role="region" aria-label="实盘记录">
        <table aria-label="实盘记录"><thead><tr></tr></thead><tbody></tbody></table>
    </div>""",
    css="""
    .history-scroll {
        max-height: 32rem;
        overflow: auto;
        border: 1px solid var(--st-border-color, #80808055);
        border-radius: .5rem;
    }
    table {
        width: 100%;
        min-width: 55rem;
        table-layout: fixed;
        border-spacing: 0;
        font-size: .875rem;
        line-height: 1.55;
    }
    th, td {
        box-sizing: border-box;
        padding: .55rem .65rem;
        text-align: left;
        vertical-align: top;
        border-bottom: 1px solid var(--st-border-color, #80808055);
        overflow-wrap: anywhere;
    }
    th {
        position: sticky;
        top: 0;
        background: var(--st-secondary-background-color, #1b2834);
    }
    th:first-child { width: 16%; }
    th:nth-child(2) { width: 12%; }
    th:nth-child(3), th:nth-child(4), th:nth-child(5) { width: 8%; }
    th:last-child { width: 18%; }
    td:nth-last-child(-n+2) { white-space: pre-wrap; }
    tbody tr { cursor: pointer; }
    tbody tr:last-child td { border-bottom: 0; }
    tbody tr:hover, tbody tr[data-selected="true"] {
        background: var(--st-secondary-background-color, #1b2834);
    }
    button {
        font: inherit;
        color: var(--st-primary-color, #47ceb1);
        text-align: left;
        cursor: pointer;
        border: 0;
        padding: 0;
        background: transparent;
    }
    button:hover, button:focus-visible { text-decoration: underline; }
    """,
    js="""
    export default function ({ data, parentElement, setTriggerValue }) {
        const header = parentElement.querySelector("thead tr");
        const body = parentElement.querySelector("tbody");
        const columns = JSON.stringify(data.columns);
        if (header.dataset.columns !== columns) {
            header.replaceChildren();
            for (const name of data.columns) {
                const cell = document.createElement("th");
                cell.scope = "col";
                cell.textContent = name;
                header.appendChild(cell);
            }
            header.dataset.columns = columns;
        }

        const records = JSON.stringify(data.rows);
        if (body.dataset.records !== records) {
            body.replaceChildren();
            for (const { hour, values } of data.rows) {
                const row = body.insertRow();
                row.dataset.hour = hour;
                const button = document.createElement("button");
                button.type = "button";
                button.textContent = values[0];
                row.insertCell().appendChild(button);
                for (const value of values.slice(1)) {
                    row.insertCell().textContent = value;
                }
            }
            body.dataset.records = records;
        }
        for (const row of body.rows) {
            const isSelected = row.dataset.hour === data.selected;
            row.dataset.selected = String(isSelected);
            row.querySelector("button").setAttribute("aria-pressed", String(isSelected));
        }
        body.onclick = (event) => {
            const row = event.target.closest("tr[data-hour]");
            if (row && (event.target.closest("button") || !window.getSelection()?.toString())) {
                setTriggerValue("hour", row.dataset.hour);
            }
        };
    }
    """,
)
