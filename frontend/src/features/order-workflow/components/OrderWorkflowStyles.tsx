export function OrderWorkflowStyles() {
  return <style jsx global>{`
        @import url("https://fonts.googleapis.com/css2?family=Manrope:wght@400;600;700;800&family=Noto+Sans+JP:wght@400;600;700;800&display=swap");
        .order-workflow-v2-root {
          background: radial-gradient(circle at top left, #f8f4ea, #f4f7f6 40%, #eef1f0 100%);
          color: #1f2a2a;
          font-family: "Manrope", "Noto Sans JP", sans-serif;
        }
        .order-workflow-v2-root,
        .order-workflow-v2-root * {
          box-sizing: border-box;
        }
        .order-workflow-v2-root .workflow-ordinary-control.MuiButton-root {
          font: inherit;
          letter-spacing: inherit;
          text-transform: none;
          min-width: 0;
          line-height: normal;
        }
        .order-workflow-v2-root .workflow-ordinary-control.MuiInputBase-root {
          line-height: normal;
        }
        .order-workflow-v2-root .workflow-ordinary-control.MuiInputBase-root .MuiInputBase-input {
          background: transparent;
          border: 0;
          border-radius: 0;
          color: inherit;
          font: inherit;
          padding: 0;
        }
        .order-workflow-v2-root .workflow-v2-page {
          background:
            radial-gradient(circle at top left, rgba(62, 110, 89, 0.14), transparent 30%),
            linear-gradient(180deg, #faf8f1 0%, #f1efe6 100%);
          min-height: 100vh;
        }
        .order-workflow-v2-root .hero {
          display: flex;
          justify-content: space-between;
          align-items: flex-start;
          gap: 24px;
          padding: 16px 24px 10px;
        }
        .order-workflow-v2-root .eyebrow {
          color: #6f6a5a;
          font-size: 12px;
          font-weight: 700;
          letter-spacing: 0.08em;
          margin: 0 0 8px;
          text-transform: uppercase;
        }
        .order-workflow-v2-root h1,
        .order-workflow-v2-root h2 {
          color: #1c2822;
          margin: 0;
        }
        .order-workflow-v2-root .subtle {
          color: #687269;
          margin: 8px 0 0;
        }
        .order-workflow-v2-root .panel {
          background: #ffffff;
          border: 1px solid rgba(25, 32, 30, 0.08);
          border-radius: 18px;
          box-shadow: 0 12px 26px rgba(27, 35, 33, 0.06);
          margin: 16px 36px;
          padding: 22px;
        }
        .order-workflow-v2-root .panel-header {
          align-items: center;
          display: flex;
          justify-content: space-between;
          gap: 16px;
          margin-bottom: 12px;
        }
        .order-workflow-v2-root .panel-header > div {
          display: flex;
          flex-direction: column;
          gap: 4px;
        }
        .order-workflow-v2-root .state-panel {
          align-items: start;
          display: grid;
          gap: 12px;
          grid-template-columns: minmax(0, 1fr) auto;
          padding: 16px 22px;
        }
        .order-workflow-v2-root .state-panel-main h2 {
          font-size: 22px;
          line-height: 1.15;
        }
        .order-workflow-v2-root .ocr-progress-inline {
          background: #edf3ef;
          border: 1px solid rgba(53, 80, 71, 0.16);
          border-radius: 999px;
          color: #355047;
          display: inline-flex;
          font-size: 13px;
          font-weight: 800;
          margin: 10px 0 0;
          padding: 6px 10px;
        }
        .order-workflow-v2-root .state-actions,
        .order-workflow-v2-root .row-actions {
          display: flex;
          flex-wrap: wrap;
          gap: 10px;
        }
        .order-workflow-v2-root .step3-top-actions {
          align-items: flex-end;
          justify-content: space-between;
        }
        .order-workflow-v2-root .step3-top-actions-left,
        .order-workflow-v2-root .step3-top-actions-right {
          align-items: flex-end;
          display: flex;
          flex-wrap: wrap;
          gap: 10px;
        }
        .order-workflow-v2-root .step3-top-actions-right {
          justify-content: flex-end;
          margin-left: auto;
        }
        .order-workflow-v2-root .state-actions {
          justify-content: flex-end;
        }
        .order-workflow-v2-root .step-page {
          display: block;
        }
        .order-workflow-v2-root .step-nav {
          display: flex;
          gap: 10px;
          margin: 16px 36px;
          overflow-x: auto;
        }
        .order-workflow-v2-root .step-nav-btn,
        .order-workflow-v2-root .workflow-ordinary-control.step-nav-btn {
          background: rgba(255, 255, 255, 0.74);
          border: 1px solid rgba(54, 82, 68, 0.14);
          border-radius: 16px;
          color: #526258;
          cursor: pointer;
          display: grid;
          gap: 4px;
          flex: 1 1 0;
          min-height: 68px;
          min-width: 0;
          padding: 12px 14px;
          text-align: left;
        }
        .order-workflow-v2-root .step-nav-btn span,
        .order-workflow-v2-root .workflow-ordinary-control.step-nav-btn span {
          color: #a15f2d;
          font-size: 11px;
          font-weight: 800;
          letter-spacing: 0.08em;
          text-transform: uppercase;
        }
        .order-workflow-v2-root .step-nav-btn strong,
        .order-workflow-v2-root .workflow-ordinary-control.step-nav-btn strong {
          color: #1c2822;
          font-size: 14px;
          overflow: hidden;
          text-overflow: ellipsis;
          white-space: nowrap;
        }
        .order-workflow-v2-root .step-nav-btn.active,
        .order-workflow-v2-root .workflow-ordinary-control.step-nav-btn.active {
          background: #1c2822;
          border-color: #1c2822;
          box-shadow: 0 12px 28px rgba(28, 40, 34, 0.16);
        }
        .order-workflow-v2-root .step-nav-btn.active span,
        .order-workflow-v2-root .workflow-ordinary-control.step-nav-btn.active span,
        .order-workflow-v2-root .step-nav-btn.active strong,
        .order-workflow-v2-root .workflow-ordinary-control.step-nav-btn.active strong {
          color: #fffdf7;
        }
        .order-workflow-v2-root .step-tag {
          color: #a15f2d;
          font-size: 12px;
          font-weight: 800;
          margin: 0 0 8px;
        }
        .order-workflow-v2-root .form-grid {
          display: grid;
          gap: 12px;
          grid-template-columns: repeat(2, minmax(0, 1fr));
          margin: 18px 0;
        }
        .order-workflow-v2-root .summary-grid {
          display: grid;
          gap: 12px;
          grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
          align-items: end;
        }
        .order-workflow-v2-root .summary-grid--compact {
          grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
          align-items: stretch;
        }
        .order-workflow-v2-root .order-info-panel {
          padding: 14px 22px;
        }
        .order-workflow-v2-root .order-info-panel .panel-header {
          margin-bottom: 8px;
        }
        .order-workflow-v2-root .order-info-panel h2 {
          font-size: 22px;
          line-height: 1.15;
        }
        .order-workflow-v2-root .order-info-panel .step-tag {
          margin-bottom: 2px;
        }
        .order-workflow-v2-root .order-info-panel .subtle {
          font-size: 13px;
          margin-top: 2px;
        }
        .order-workflow-v2-root .summary-grid--order-info {
          gap: 8px;
          grid-template-columns: repeat(auto-fit, minmax(130px, 1fr));
        }
        .order-workflow-v2-root .summary-primary-card {
          background: #f8fbfa;
          border: 1px solid rgba(25, 32, 30, 0.08);
          border-radius: 12px;
          padding: 10px 12px;
        }
        .order-workflow-v2-root .summary-grid--order-info .summary-primary-card {
          min-height: 62px;
          padding: 8px 10px;
        }
        .order-workflow-v2-root .summary-grid--order-info .field-label {
          font-size: 11px;
          letter-spacing: 0.04em;
        }
        .order-workflow-v2-root .summary-value {
          font-weight: 700;
          margin: 4px 0 0;
        }
        .order-workflow-v2-root .summary-grid--order-info .summary-value {
          font-size: 16px;
          line-height: 1.15;
          margin-top: 2px;
        }
        .order-workflow-v2-root .summary-subline {
          color: #687269;
          font-size: 12px;
          font-weight: 700;
          margin: 4px 0 0;
        }
        .order-workflow-v2-root .summary-grid--order-info .summary-subline {
          font-size: 11px;
          line-height: 1.2;
          margin-top: 2px;
        }
        .order-workflow-v2-root .wrap-grid {
          display: grid;
          gap: 16px;
          grid-template-columns: repeat(auto-fit, minmax(min(420px, 100%), 1fr));
          align-items: start;
          margin-top: 16px;
        }
        .order-workflow-v2-root .bag-summary-note {
          grid-column: 1 / -1;
          margin: 0;
        }
        .order-workflow-v2-root .date-group {
          background: #ffffff;
          border: 1px solid rgba(25, 32, 30, 0.08);
          border-radius: 14px;
          padding: 12px;
        }
        .order-workflow-v2-root .date-group-header {
          align-items: center;
          color: #354341;
          display: flex;
          font-size: 13px;
          font-weight: 700;
          gap: 8px;
          margin-bottom: 10px;
        }
        .order-workflow-v2-root .date-group-title {
          white-space: nowrap;
        }
        .order-workflow-v2-root .group-count {
          background: #edf3ef;
          border-radius: 999px;
          color: #355047;
          font-size: 12px;
          font-weight: 800;
          padding: 3px 9px;
        }
        .order-workflow-v2-root .date-group .table-wrap,
        .order-workflow-v2-root .output-preview .table-wrap {
          max-height: 360px;
          overflow: auto;
        }
        .order-workflow-v2-root .date-group table,
        .order-workflow-v2-root .output-preview table {
          border-collapse: collapse;
          min-width: 620px;
          width: 100%;
        }
        .order-workflow-v2-root .date-group th,
        .order-workflow-v2-root .date-group td,
        .order-workflow-v2-root .output-preview th,
        .order-workflow-v2-root .output-preview td {
          border-bottom: 1px solid #e6dfcf;
          font-size: 12px;
          padding: 7px 8px;
          text-align: left;
          white-space: nowrap;
        }
        .order-workflow-v2-root .date-group th,
        .order-workflow-v2-root .output-preview th {
          background: #f7f4eb;
          color: #344238;
          font-weight: 800;
          position: sticky;
          top: 0;
          z-index: 1;
        }
        .order-workflow-v2-root .bag-total-qty {
          color: #1f2a2a;
          font-weight: 800;
        }
        .order-workflow-v2-root .bag-count-badge {
          align-items: center;
          background: #edf3ef;
          border-radius: 999px;
          color: #355047;
          display: inline-flex;
          font-size: 12px;
          font-weight: 800;
          justify-content: center;
          min-width: 70px;
          padding: 4px 10px;
        }
        .order-workflow-v2-root .bag-count-badge.split {
          background: #efe6d6;
          color: #7d4a18;
        }
        .order-workflow-v2-root .bag-calc-breakdown {
          color: #566663;
          display: inline-block;
          font-size: 12px;
          margin-left: 8px;
        }
        .order-workflow-v2-root .bag-calc-result-cell {
          min-width: 112px;
        }
        .order-workflow-v2-root .outputs {
          display: flex;
          flex-wrap: wrap;
          gap: 12px;
          margin-top: 16px;
        }
        .order-workflow-v2-root .output-card {
          align-items: center;
          background: rgba(255, 255, 255, 0.9);
          border: 1px solid rgba(25, 32, 30, 0.08);
          border-radius: 14px;
          display: flex;
          flex-wrap: wrap;
          gap: 8px;
          padding: 8px;
        }
        .order-workflow-v2-root .output-link {
          background: #fbfbf9;
          border: 1px solid rgba(25, 32, 30, 0.08);
          border-radius: 12px;
          color: inherit;
          font-weight: 800;
          padding: 10px 16px;
        }
        .order-workflow-v2-root .output-preview,
        .order-workflow-v2-root .empty-result-panel {
          background: #fffdf7;
          border: 1px solid rgba(25, 32, 30, 0.08);
          border-radius: 14px;
          margin-top: 16px;
          padding: 12px;
        }
        .order-workflow-v2-root .output-preview summary {
          color: #354341;
          cursor: pointer;
          font-size: 13px;
          font-weight: 800;
          list-style: none;
          margin-bottom: 10px;
        }
        .order-workflow-v2-root .output-preview summary::-webkit-details-marker {
          display: none;
        }
        .order-workflow-v2-root .summary-actions {
          align-items: flex-end;
          display: flex;
          flex-wrap: wrap;
          gap: 12px;
          margin-top: 12px;
        }
        .order-workflow-v2-root .summary-actions.compact {
          margin-top: 0;
        }
        .order-workflow-v2-root .summary-actions .field {
          flex: 1;
          min-width: 240px;
        }
        .order-workflow-v2-root .step1-facility-block {
          background: #f8fbfa;
          border: 1px solid rgba(25, 32, 30, 0.1);
          border-radius: 12px;
          margin: 14px 0 16px;
          padding: 12px;
        }
        .order-workflow-v2-root .step1-current-strip {
          align-items: flex-end;
          background: #fffdf7;
          border: 1px solid #e5dece;
          border-radius: 12px;
          color: #4b5d54;
          display: flex;
          flex-wrap: wrap;
          font-size: 12px;
          font-weight: 800;
          gap: 8px;
          justify-content: space-between;
          margin-bottom: 12px;
          padding: 8px 10px;
        }
        .order-workflow-v2-root .step1-current-pills {
          display: flex;
          flex-wrap: wrap;
          gap: 8px;
        }
        .order-workflow-v2-root .step1-current-pills span,
        .order-workflow-v2-root .step1-selection-summary {
          background: #eef3ef;
          border-radius: 999px;
          padding: 4px 9px;
        }
        .order-workflow-v2-root .step1-selection-summary {
          align-items: center;
          background: #f7f4eb;
          color: #354341;
          display: flex;
          gap: 8px;
          margin-left: auto;
        }
        .order-workflow-v2-root .step1-selection-summary span {
          color: #687269;
          font-weight: 800;
        }
        .order-workflow-v2-root .step1-control-grid {
          display: grid;
          gap: 12px;
          grid-template-columns: minmax(320px, 0.9fr) minmax(360px, 1.1fr);
          align-items: start;
        }
        .order-workflow-v2-root .step1-control-column {
          display: grid;
          gap: 12px;
        }
        .order-workflow-v2-root .step1-week-range {
          display: flex;
          flex-direction: column;
          gap: 8px;
          margin-top: 10px;
        }
        .order-workflow-v2-root .context-suggestion-card {
          align-items: flex-start;
          background: #fffaf0;
          border: 1px solid #ead7af;
          border-radius: 14px;
          display: flex;
          gap: 12px;
          justify-content: space-between;
          margin-top: 12px;
          padding: 12px;
        }
        .order-workflow-v2-root .context-suggestion-card.compact {
          margin-top: 0;
          min-height: 98px;
        }
        .order-workflow-v2-root .context-suggestion-card.muted {
          background: #f7f5ee;
          border-color: #e2ddcf;
        }
        .order-workflow-v2-root .context-suggestion-card h3 {
          color: #1c2822;
          font-size: 16px;
          margin: 4px 0 0;
        }
        .order-workflow-v2-root .context-suggestion-candidates {
          color: #5d665f;
          font-size: 12px;
          margin: 8px 0 0;
          padding-left: 18px;
        }
        .order-workflow-v2-root .context-suggestion-candidates li + li {
          margin-top: 4px;
        }
        .order-workflow-v2-root .field {
          display: flex;
          flex-direction: column;
          gap: 6px;
        }
        .order-workflow-v2-root .exception-range-details {
          background: #fffdf7;
          border: 1px dashed #d7d1c0;
          border-radius: 12px;
          padding: 10px 12px;
        }
        .order-workflow-v2-root .exception-range-details summary {
          color: #5f7b74;
          cursor: pointer;
          font-size: 12px;
          font-weight: 900;
          list-style: none;
        }
        .order-workflow-v2-root .exception-range-details summary::-webkit-details-marker {
          display: none;
        }
        .order-workflow-v2-root .step1-action-row {
          align-items: end;
          background: #fffdf7;
          border: 1px solid #e5dece;
          border-radius: 14px;
          display: flex;
          flex-wrap: wrap;
          gap: 12px;
          margin-top: 12px;
          padding: 12px;
        }
        .order-workflow-v2-root .ocr-mode-field {
          min-width: 170px;
        }
        .order-workflow-v2-root .workflow-warning {
          background: #fff8e6;
          border: 1px solid #ebd6a7;
          border-radius: 12px;
          color: #775316;
          font-size: 13px;
          font-weight: 700;
          margin: 10px 0 0;
          padding: 10px 12px;
        }
        .order-workflow-v2-root .field-label {
          color: #5f7b74;
          font-size: 12px;
          font-weight: 800;
          letter-spacing: 0.06em;
          text-transform: uppercase;
        }
        .order-workflow-v2-root .warning-banner {
          background: #fff8e6;
          border: 1px solid #ebd6a7;
          border-radius: 12px;
          color: #775316;
          font-size: 13px;
          margin-top: 12px;
          padding: 10px 12px;
        }
        .order-workflow-v2-root .warning-banner p {
          margin: 0;
        }
        .order-workflow-v2-root .warning-banner p + p {
          margin-top: 6px;
        }
        .order-workflow-v2-root .facility-template-resolution {
          align-items: flex-start;
          border-radius: 14px;
          display: flex;
          flex-wrap: wrap;
          gap: 14px;
          justify-content: space-between;
          margin-top: 12px;
          padding: 14px;
        }
        .order-workflow-v2-root .facility-template-resolution.blocked {
          background: #fff1e8;
          border: 1px solid #e8b48f;
        }
        .order-workflow-v2-root .facility-template-resolution.resolved {
          background: #eef8f1;
          border: 1px solid #b8dbc4;
        }
        .order-workflow-v2-root .facility-template-resolution-copy {
          min-width: 260px;
          flex: 1;
        }
        .order-workflow-v2-root .facility-template-resolution-copy strong {
          color: #1c2822;
          display: block;
          font-size: 14px;
          margin-bottom: 4px;
        }
        .order-workflow-v2-root .facility-template-resolution-copy p {
          margin: 0;
        }
        .order-workflow-v2-root .facility-template-register {
          display: flex;
          flex: 1;
          flex-wrap: wrap;
          gap: 10px;
          min-width: 320px;
        }
        .order-workflow-v2-root .facility-template-register .toolbar-field {
          flex: 1;
          min-width: 260px;
        }
        .order-workflow-v2-root .facility-template-register .subtle {
          flex-basis: 100%;
        }
        .order-workflow-v2-root .facility-template-editor {
          background: #fffdf7;
          border: 1px solid rgba(25, 32, 30, 0.1);
          border-radius: 14px;
          margin-top: 12px;
          padding: 14px;
        }
        .order-workflow-v2-root .facility-template-editor-header {
          align-items: flex-start;
          display: flex;
          justify-content: space-between;
          gap: 12px;
        }
        .order-workflow-v2-root .facility-template-editor-header strong {
          color: #1c2822;
          display: block;
          font-size: 14px;
          margin-bottom: 4px;
        }
        .order-workflow-v2-root .facility-template-editor-body {
          display: grid;
          gap: 12px;
          margin-top: 12px;
        }
        .order-workflow-v2-root .facility-template-callout {
          background: #fff8e6;
          border: 1px solid #ebd6a7;
          border-radius: 12px;
          color: #775316;
          font-size: 13px;
          padding: 10px 12px;
        }
        .order-workflow-v2-root .facility-template-callout p {
          margin: 0;
        }
        .order-workflow-v2-root .facility-template-actions,
        .order-workflow-v2-root .facility-template-row-actions {
          align-items: center;
          display: flex;
          flex-wrap: wrap;
          gap: 8px;
        }
        .order-workflow-v2-root .facility-template-actions .input,
        .order-workflow-v2-root .facility-template-actions .workflow-ordinary-control.input {
          min-width: 180px;
        }
        .order-workflow-v2-root .facility-template-table-wrap {
          border: 1px solid #d7d1c0;
          border-radius: 12px;
          max-height: 420px;
          overflow: auto;
        }
        .order-workflow-v2-root .facility-template-table {
          border-collapse: collapse;
          min-width: 920px;
          width: 100%;
        }
        .order-workflow-v2-root .facility-template-table th,
        .order-workflow-v2-root .facility-template-table td {
          border-bottom: 1px solid #e5dece;
          font-size: 12px;
          padding: 7px 8px;
          vertical-align: top;
        }
        .order-workflow-v2-root .facility-template-table th {
          background: #f4eddd;
          color: #405045;
          font-weight: 800;
          position: sticky;
          text-align: left;
          top: 0;
          z-index: 1;
        }
        .order-workflow-v2-root .facility-template-table .input,
        .order-workflow-v2-root .facility-template-table .workflow-ordinary-control.input {
          min-width: 120px;
          padding: 7px 8px;
        }
        .order-workflow-v2-root .expanded-cell-toggle {
          min-width: 170px;
        }
        .order-workflow-v2-root .pdf-preview-panel {
          border: 1px solid #d7d1c0;
          border-radius: 16px;
          margin: 18px 0;
          overflow: hidden;
          background: #fffdf7;
        }
        .order-workflow-v2-root .pdf-preview-header {
          align-items: center;
          border-bottom: 1px solid #e5dece;
          display: flex;
          justify-content: space-between;
          gap: 16px;
          padding: 14px 16px;
        }
        .order-workflow-v2-root .pdf-preview-header h3 {
          color: #1c2822;
          margin: 0;
        }
        .order-workflow-v2-root .pdf-frame {
          background: #fff;
          border: 1px solid #ddd;
          border-radius: 12px;
          display: block;
          height: 520px;
          width: 100%;
        }
        .order-workflow-v2-root .pdf-frame-wide {
          min-height: 640px;
        }
        .order-workflow-v2-root .pdf-placeholder {
          align-items: center;
          color: #687269;
          background: #f9f7f2;
          display: flex;
          font-weight: 800;
          height: 420px;
          justify-content: center;
        }
        .order-workflow-v2-root label {
          color: #455248;
          display: grid;
          font-size: 13px;
          font-weight: 700;
          gap: 6px;
        }
        .order-workflow-v2-root input,
        .order-workflow-v2-root select,
        .order-workflow-v2-root textarea,
        .order-workflow-v2-root .workflow-ordinary-control.MuiInputBase-root {
          background: #fffdf7;
          border: 1px solid #d7d1c0;
          border-radius: 12px;
          color: #1c2822;
          font: inherit;
          padding: 10px 12px;
        }
        .order-workflow-v2-root textarea,
        .order-workflow-v2-root .workflow-ordinary-control.MuiInputBase-multiline {
          font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
          min-height: 260px;
          width: 100%;
        }
        .order-workflow-v2-root .sheet-table-wrap {
          border: 1px solid #d7d1c0;
          border-radius: 14px;
          margin-top: 16px;
          max-height: 72vh;
          overflow: auto;
        }
        .order-workflow-v2-root .step3-workspace {
          display: grid;
          gap: 16px;
          margin-top: 16px;
        }
        .order-workflow-v2-root .step3-workspace.side-by-side {
          grid-template-columns: minmax(680px, 1.18fr) minmax(470px, 0.82fr);
        }
        .order-workflow-v2-root .step3-workspace.stacked {
          grid-template-columns: 1fr;
        }
        .order-workflow-v2-root .step3-overlay-pane,
        .order-workflow-v2-root .step3-sheet-pane {
          border: 1px solid #d7d1c0;
          border-radius: 16px;
          overflow: hidden;
          background: #fffdf7;
          min-width: 0;
        }
        .order-workflow-v2-root .step3-overlay-canvas {
          background: #fff;
          max-height: 82vh;
          overflow: auto;
          position: relative;
        }
        .order-workflow-v2-root .step3-overlay-image {
          display: block;
          min-width: 920px;
          width: 100%;
        }
        .order-workflow-v2-root .step3-overlay-pdf {
          background: #fff;
          border: 0;
          display: block;
          height: 82vh;
          min-height: 760px;
          min-width: 920px;
          width: 100%;
        }
        .order-workflow-v2-root .overlay-row-highlight,
        .order-workflow-v2-root .overlay-col-highlight,
        .order-workflow-v2-root .overlay-cell-highlight {
          pointer-events: none;
          position: absolute;
          z-index: 3;
        }
        .order-workflow-v2-root .overlay-row-highlight {
          background: rgba(255, 192, 64, 0.22);
          border: 2px solid rgba(222, 139, 28, 0.5);
        }
        .order-workflow-v2-root .overlay-col-highlight {
          background: rgba(69, 142, 255, 0.18);
          border: 2px solid rgba(38, 110, 214, 0.45);
        }
        .order-workflow-v2-root .overlay-cell-highlight {
          border: 3px solid #e6532e;
          box-shadow: 0 0 0 2px rgba(255, 255, 255, 0.78);
        }
        .order-workflow-v2-root .overlay-cursor-caption {
          border-radius: 999px;
          box-shadow: 0 6px 18px rgba(21, 28, 24, 0.16);
          font-size: 13px;
          font-weight: 900;
          left: 12px;
          padding: 7px 10px;
          position: sticky;
          top: 12px;
          z-index: 4;
        }
        .order-workflow-v2-root .overlay-cursor-caption.ready {
          background: rgba(255, 247, 209, 0.94);
          color: #b53018;
        }
        .order-workflow-v2-root .overlay-cursor-caption.missing {
          background: rgba(232, 238, 244, 0.94);
          color: #46515a;
        }
        .order-workflow-v2-root .sheet-review-overlay {
          inset: 0;
          pointer-events: none;
          position: absolute;
          z-index: 5;
        }
        .order-workflow-v2-root .sheet-review-value {
          color: #c42d1c;
          font-size: 16px;
          font-weight: 950;
          line-height: 1;
          padding: 0;
          position: absolute;
          text-align: center;
          transform: translateX(-100%);
          text-shadow: 0 1px 1px rgba(255, 255, 255, 0.8);
          white-space: nowrap;
        }
        .order-workflow-v2-root .sheet-review-fallback-note {
          background: rgba(255, 247, 232, 0.92);
          border: 1px solid #ead6b0;
          border-radius: 999px;
          color: #8b5b1f;
          font-size: 12px;
          font-weight: 800;
          left: 12px;
          padding: 7px 10px;
          position: absolute;
          top: 12px;
        }
        .order-workflow-v2-root .pre-save-checks {
          align-self: center;
          background: #fff7e8;
          border: 1px solid #ead6b0;
          border-radius: 999px;
          color: #8b5b1f;
          font-size: 12px;
          font-weight: 800;
          padding: 7px 10px;
        }
        .order-workflow-v2-root .pre-save-checks.ready {
          background: #edf3ef;
          border-color: rgba(47, 125, 82, 0.24);
          color: #2f7d52;
        }
        .order-workflow-v2-root .sheet-toolbar {
          border-bottom: 1px solid #e5dece;
          display: grid;
          gap: 10px;
          padding: 12px;
        }
        .order-workflow-v2-root .toolbar-row {
          align-items: end;
          display: flex;
          flex-wrap: wrap;
          gap: 10px;
        }
        .order-workflow-v2-root .toolbar-field {
          display: grid;
          gap: 5px;
          min-width: 150px;
        }
        .order-workflow-v2-root .toolbar-field span {
          color: #5f7b74;
          font-size: 11px;
          font-weight: 800;
        }
        .order-workflow-v2-root .compact-input,
        .order-workflow-v2-root .workflow-ordinary-control.compact-input {
          max-width: 120px;
          min-height: 38px;
          padding: 8px 10px;
        }
        .order-workflow-v2-root .ocr-run-options {
          background: #f8fbfa;
          border: 1px solid rgba(25, 32, 30, 0.1);
          border-radius: 14px;
          display: flex;
          flex-wrap: wrap;
          gap: 10px;
          padding: 10px;
          width: 100%;
        }
        .order-workflow-v2-root .ocr-run-options.compact {
          margin-top: 12px;
        }
        .order-workflow-v2-root .inline-details {
          flex-basis: 100%;
        }
        .order-workflow-v2-root .inline-details summary {
          cursor: pointer;
          font-weight: 800;
        }
        .order-workflow-v2-root .ocr-llm-prompt-textarea,
        .order-workflow-v2-root .workflow-ordinary-control.ocr-llm-prompt-textarea {
          margin-top: 8px;
          min-height: 120px;
          width: 100%;
        }
        .order-workflow-v2-root .sheet-table {
          border-collapse: separate;
          border-spacing: 0;
          min-width: 100%;
          width: max-content;
        }
        .order-workflow-v2-root .compact-sheet-table {
          font-size: 11px;
        }
        .order-workflow-v2-root .sheet-table th,
        .order-workflow-v2-root .sheet-table td {
          border-bottom: 1px solid #e5dece;
          border-right: 1px solid #e5dece;
          padding: 0;
        }
        .order-workflow-v2-root .sheet-table th {
          background: #f4eddd;
          color: #405045;
          font-size: 11px;
          min-width: 52px;
          padding: 6px 6px;
          position: sticky;
          top: 0;
          z-index: 1;
        }
        .order-workflow-v2-root .sheet-table th:first-child {
          left: 0;
          min-width: 34px;
          position: sticky;
          z-index: 2;
        }
        .order-workflow-v2-root .sheet-table .sheet-row-index-col {
          max-width: 34px;
          min-width: 34px;
          width: 34px;
        }
        .order-workflow-v2-root .sheet-table tbody tr.sheet-row-date-boundary th,
        .order-workflow-v2-root .sheet-table tbody tr.sheet-row-date-boundary td {
          border-top: 3px solid #7f8790;
        }
        .order-workflow-v2-root .sheet-table tbody tr.sheet-row-daypart-boundary th,
        .order-workflow-v2-root .sheet-table tbody tr.sheet-row-daypart-boundary td {
          border-top: 2px solid #aeb7bf;
        }
        .order-workflow-v2-root .sheet-table tbody tr.sheet-row-morning th,
        .order-workflow-v2-root .sheet-table tbody tr.sheet-row-morning td,
        .order-workflow-v2-root .sheet-table tbody tr.sheet-row-morning td input {
          background: #fff7e8;
        }
        .order-workflow-v2-root .sheet-table tbody tr.sheet-row-noon th,
        .order-workflow-v2-root .sheet-table tbody tr.sheet-row-noon td,
        .order-workflow-v2-root .sheet-table tbody tr.sheet-row-noon td input {
          background: #edf7ff;
        }
        .order-workflow-v2-root .sheet-table tbody tr.sheet-row-evening th,
        .order-workflow-v2-root .sheet-table tbody tr.sheet-row-evening td,
        .order-workflow-v2-root .sheet-table tbody tr.sheet-row-evening td input {
          background: #eff9ee;
        }
        .order-workflow-v2-root .sheet-table tbody th {
          top: auto;
        }
        .order-workflow-v2-root .sheet-table td.sticky-structural-col,
        .order-workflow-v2-root .sheet-table th.sticky-structural-col {
          position: sticky;
          z-index: 2;
        }
        .order-workflow-v2-root .sheet-table thead th.sticky-structural-col {
          z-index: 3;
        }
        .order-workflow-v2-root .sheet-quantity-actions {
          display: grid;
          gap: 3px;
          font-size: 11px;
          color: #8a4b12;
          padding: 3px;
        }
        .order-workflow-v2-root .sheet-quantity-actions button {
          padding: 2px 3px;
          white-space: normal;
        }
        .order-workflow-v2-root .sheet-input-wrap {
          position: relative;
        }
        .order-workflow-v2-root .sheet-table td input {
          background: #fffdf7;
          border: 0;
          border-radius: 0;
          min-width: 48px;
          padding: 4px 5px;
          width: 100%;
        }
        .order-workflow-v2-root .sheet-table th.sheet-col-date,
        .order-workflow-v2-root .sheet-table td.sheet-col-date,
        .order-workflow-v2-root .sheet-table td.sheet-col-date .sheet-input-wrap,
        .order-workflow-v2-root .sheet-table td.sheet-col-date input {
          min-width: 52px;
          width: 52px;
        }
        .order-workflow-v2-root .sheet-table th.sheet-col-daypart,
        .order-workflow-v2-root .sheet-table td.sheet-col-daypart,
        .order-workflow-v2-root .sheet-table td.sheet-col-daypart .sheet-input-wrap,
        .order-workflow-v2-root .sheet-table td.sheet-col-daypart input {
          min-width: 42px;
          width: 42px;
        }
        .order-workflow-v2-root .sheet-table th.sheet-col-menu,
        .order-workflow-v2-root .sheet-table td.sheet-col-menu,
        .order-workflow-v2-root .sheet-table td.sheet-col-menu .sheet-input-wrap,
        .order-workflow-v2-root .sheet-table td.sheet-col-menu input {
          min-width: 170px;
          width: 170px;
        }
        .order-workflow-v2-root .sheet-table th.sheet-col-quantity,
        .order-workflow-v2-root .sheet-table td.sheet-col-quantity,
        .order-workflow-v2-root .sheet-table td.sheet-col-quantity .sheet-input-wrap,
        .order-workflow-v2-root .sheet-table td.sheet-col-quantity input {
          min-width: 58px;
          width: 58px;
        }
        .order-workflow-v2-root .sheet-table td.sticky-structural-col input {
          background: inherit;
        }
        .order-workflow-v2-root .sheet-table input[readonly] {
          color: #344238;
          cursor: default;
          font-weight: 700;
        }
        .order-workflow-v2-root .confidence-high input {
          color: #111827;
          font-weight: 800;
        }
        .order-workflow-v2-root .confidence-medium input {
          color: #0a6b89;
        }
        .order-workflow-v2-root .confidence-low input {
          color: #a15f2d;
        }
        .order-workflow-v2-root .below-confidence-threshold {
          opacity: 0.5;
        }
        .order-workflow-v2-root .sheet-overlay-suggestion {
          color: #d7351d;
          font-size: 11px;
          font-weight: 900;
          position: absolute;
          right: 2px;
          top: -8px;
          z-index: 2;
        }
        .order-workflow-v2-root .sheet-cell-candidate {
          border-radius: 999px;
          font-size: 10px;
          font-weight: 900;
          left: 2px;
          max-width: calc(100% - 4px);
          overflow: hidden;
          padding: 1px 5px;
          pointer-events: none;
          position: absolute;
          text-overflow: ellipsis;
          top: -9px;
          white-space: nowrap;
          z-index: 3;
        }
        .order-workflow-v2-root .sheet-cell-candidate-ai {
          background: rgba(221, 246, 255, 0.94);
          color: #075985;
        }
        .order-workflow-v2-root .sheet-cell-candidate-anomaly {
          background: rgba(255, 237, 213, 0.96);
          color: #b45309;
          top: 23px;
        }
        .order-workflow-v2-root .sheet-table td.sheet-auto-edit-candidate,
        .order-workflow-v2-root .sheet-table td.sheet-auto-edit-candidate input {
          background: #e0f7ff !important;
        }
        .order-workflow-v2-root .sheet-table td.sheet-auto-edit-selected {
          box-shadow: inset 0 0 0 3px #0284c7;
        }
        .order-workflow-v2-root .sheet-table td.sheet-anomaly-high,
        .order-workflow-v2-root .sheet-table td.sheet-anomaly-high input {
          background: #ffd9cc !important;
        }
        .order-workflow-v2-root .sheet-table td.sheet-anomaly-medium,
        .order-workflow-v2-root .sheet-table td.sheet-anomaly-medium input {
          background: #fff0b8 !important;
        }
        .order-workflow-v2-root .sheet-table td.sheet-anomaly-low,
        .order-workflow-v2-root .sheet-table td.sheet-anomaly-low input {
          background: #e8f0ff !important;
        }
        .order-workflow-v2-root .sheet-table td.sheet-anomaly-selected {
          box-shadow: inset 0 0 0 3px #e6532e;
        }
        .order-workflow-v2-root .sheet-table td.sheet-auto-edit-selected.sheet-anomaly-selected {
          box-shadow: inset 0 0 0 3px #0284c7, inset 0 0 0 6px #e6532e;
        }
        .order-workflow-v2-root .llm-review-panel,
        .order-workflow-v2-root .anomaly-review-panel {
          background: #fff8e8;
          border: 1px solid #e8d6af;
          border-radius: 14px;
          display: grid;
          gap: 8px;
          margin-top: 10px;
          padding: 12px;
        }
        .order-workflow-v2-root .anomaly-table-wrap {
          max-height: 360px;
          overflow: auto;
        }
        .order-workflow-v2-root .anomaly-table {
          border-collapse: collapse;
          font-size: 12px;
          min-width: 1080px;
          width: 100%;
        }
        .order-workflow-v2-root .anomaly-table th,
        .order-workflow-v2-root .anomaly-table td {
          border-bottom: 1px solid #eadfcb;
          padding: 7px 8px;
          text-align: left;
          vertical-align: top;
        }
        .order-workflow-v2-root .anomaly-table tr.anomaly-high td {
          background: #fff0e8;
        }
        .order-workflow-v2-root .anomaly-table tr.anomaly-medium td {
          background: #fff8e8;
        }
        .order-workflow-v2-root .anomaly-table tbody tr {
          cursor: pointer;
        }
        .order-workflow-v2-root .anomaly-table tr.selected-anomaly-row td {
          box-shadow: inset 0 -2px 0 #e6532e, inset 0 2px 0 #e6532e;
        }
        .order-workflow-v2-root .auto-edit-table tbody tr {
          cursor: pointer;
        }
        .order-workflow-v2-root .auto-edit-table tr.auto-edit-candidate-row td {
          background: #f0fbff;
        }
        .order-workflow-v2-root .auto-edit-table tr.selected-auto-edit-row td {
          box-shadow: inset 0 -2px 0 #0284c7, inset 0 2px 0 #0284c7;
        }
        .order-workflow-v2-root .anomaly-menu-cell {
          min-width: 180px;
        }
        .order-workflow-v2-root .step3-anomaly-table-wrap {
          max-height: 260px;
        }
        .order-workflow-v2-root .anomaly-review-panel.ok {
          background: #edf7ef;
          border-color: #c8e1cc;
        }
        .order-workflow-v2-root .anomaly-review-panel.pending {
          background: #f5f1e7;
          border-color: #ddd5c2;
        }
        .order-workflow-v2-root .llm-review-header {
          align-items: center;
          display: flex;
          gap: 12px;
          justify-content: space-between;
        }
        .order-workflow-v2-root .llm-review-list {
          display: grid;
          gap: 6px;
          list-style: none;
          margin: 0;
          padding: 0;
        }
        .order-workflow-v2-root .llm-review-list li {
          background: rgba(255, 253, 247, 0.82);
          border-radius: 10px;
          cursor: pointer;
          padding: 8px 10px;
        }
        .order-workflow-v2-root .llm-review-list li.auto-edit-candidate-row {
          border-left: 4px solid #38bdf8;
        }
        .order-workflow-v2-root .llm-review-list li.selected-auto-edit-row {
          background: #e0f7ff;
          box-shadow: inset 0 0 0 2px #0284c7;
        }
        .order-workflow-v2-root .candidate-location {
          color: #075985;
          display: inline-block;
          font-weight: 900;
          margin-right: 8px;
        }
        .order-workflow-v2-root .candidate-change {
          color: #0f172a;
          display: inline-block;
          font-weight: 800;
          margin-right: 6px;
        }
        .order-workflow-v2-root .row-apply-button,
        .order-workflow-v2-root .workflow-ordinary-control.row-apply-button {
          margin-left: 8px;
          vertical-align: middle;
        }
        .order-workflow-v2-root .llm-review-list li.anomaly-high {
          box-shadow: inset 4px 0 0 #d7351d;
        }
        .order-workflow-v2-root .llm-review-list li.anomaly-medium {
          box-shadow: inset 4px 0 0 #d58b2c;
        }
        .order-workflow-v2-root .json-details {
          margin-top: 16px;
        }
        .order-workflow-v2-root .json-details summary {
          color: #687269;
          cursor: pointer;
          font-weight: 800;
          margin-bottom: 10px;
        }
        .order-workflow-v2-root .btn,
        .order-workflow-v2-root .workflow-ordinary-control.btn,
        .order-workflow-v2-root .ghost-link {
          align-items: center;
          background: #f0eadc;
          border: 0;
          border-radius: 999px;
          color: #1c2822;
          cursor: pointer;
          display: inline-flex;
          font-weight: 800;
          justify-content: center;
          min-height: 40px;
          padding: 0 16px;
          text-decoration: none;
        }
        .order-workflow-v2-root .btn.primary,
        .order-workflow-v2-root .workflow-ordinary-control.btn.primary {
          background: #1c2822;
          color: #fffdf7;
        }
        .order-workflow-v2-root .btn.ghost,
        .order-workflow-v2-root .workflow-ordinary-control.btn.ghost {
          background: #ebe5d5;
        }
        .order-workflow-v2-root .btn.ghost.active,
        .order-workflow-v2-root .workflow-ordinary-control.btn.ghost.active {
          background: #f4c78d;
          color: #1c2822;
        }
        .order-workflow-v2-root .btn.tiny,
        .order-workflow-v2-root .workflow-ordinary-control.btn.tiny {
          font-size: 12px;
          min-height: 30px;
          padding: 0 10px;
        }
        .order-workflow-v2-root .btn.danger,
        .order-workflow-v2-root .workflow-ordinary-control.btn.danger {
          background: #f5d5cb;
          color: #8a2c18;
        }
        .order-workflow-v2-root .btn:disabled,
        .order-workflow-v2-root .workflow-ordinary-control.btn:disabled {
          cursor: not-allowed;
          opacity: 0.48;
        }
        .order-workflow-v2-root .notice {
          border-radius: 14px;
          font-weight: 700;
          margin: 12px 36px;
          padding: 12px 16px;
        }
        .order-workflow-v2-root .notice.success {
          background: #e7f4e8;
          color: #24552b;
        }
        .order-workflow-v2-root .notice.error {
          background: #f8dfd8;
          color: #8a2c18;
        }
        .order-workflow-v2-root .notice.warning {
          background: #fff3d8;
          color: #7a4a0f;
        }
        .order-workflow-v2-root .inline-action-btn,
        .order-workflow-v2-root .workflow-ordinary-control.inline-action-btn {
          background: #fffdf7;
          border: 1px solid #c9bda2;
          border-radius: 999px;
          color: #162019;
          cursor: pointer;
          font-weight: 800;
          margin-left: 10px;
          padding: 4px 10px;
        }
        .order-workflow-v2-root .quad-review-summary {
          background: #fbf7ed;
          border: 1px solid #ddd5c2;
          border-radius: 14px;
          display: grid;
          gap: 10px;
          grid-template-columns: 120px 1fr 1fr 1.4fr;
          margin: 14px 0;
          padding: 12px;
        }
        .order-workflow-v2-root .quad-review-summary p {
          margin: 2px 0 0;
        }
        .order-workflow-v2-root .quad-review-actions {
          align-items: center;
          display: flex;
          flex-wrap: wrap;
          gap: 10px;
          margin: 12px 0;
        }
        .order-workflow-v2-root .quad-order-guide {
          align-items: center;
          background: #fbf7ed;
          border: 1px solid #ddd5c2;
          border-radius: 14px;
          display: flex;
          gap: 16px;
          justify-content: space-between;
          margin: 12px 0;
          padding: 12px;
        }
        .order-workflow-v2-root .quad-order-guide .workflow-warning {
          margin: 0 0 6px;
        }
        .order-workflow-v2-root .quad-order-diagram {
          flex: 0 0 220px;
          height: 150px;
        }
        .order-workflow-v2-root .quad-order-box {
          fill: #fffdf7;
          stroke: #162019;
          stroke-width: 3;
        }
        .order-workflow-v2-root .quad-order-arrow {
          fill: none;
          stroke: #58766c;
          stroke-linecap: round;
          stroke-width: 4;
        }
        .order-workflow-v2-root .quad-order-arrow-head {
          fill: #58766c;
        }
        .order-workflow-v2-root .quad-order-point circle {
          fill: #2f7dff;
          stroke: #fffdf7;
          stroke-width: 4;
        }
        .order-workflow-v2-root .quad-order-point text {
          fill: #fffdf7;
          font-size: 13px;
          font-weight: 900;
          text-anchor: middle;
        }
        .order-workflow-v2-root .quad-review-canvas-wrap {
          background: #ffffff;
          border: 1px solid #ddd5c2;
          border-radius: 16px;
          max-height: 78vh;
          overflow: auto;
        }
        .order-workflow-v2-root .quad-review-canvas {
          position: relative;
          width: min(100%, 1120px);
        }
        .order-workflow-v2-root .quad-review-canvas img {
          display: block;
          width: 100%;
        }
        .order-workflow-v2-root .quad-clickable-image {
          cursor: crosshair;
        }
        .order-workflow-v2-root .quad-review-canvas svg {
          inset: 0;
          pointer-events: none;
          position: absolute;
          width: 100%;
          height: 100%;
        }
        .order-workflow-v2-root .quad-estimate-polygon {
          fill: rgba(236, 74, 55, 0.08);
          stroke: #ec4a37;
          stroke-width: 6;
        }
        .order-workflow-v2-root .quad-active-polyline {
          fill: none;
          stroke: #2f7dff;
          stroke-width: 8;
        }
        .order-workflow-v2-root .quad-estimate-point {
          fill: #ec4a37;
          stroke: #fff;
          stroke-width: 5;
        }
        .order-workflow-v2-root .quad-manual-point {
          fill: #2f7dff;
          stroke: #fff;
          stroke-width: 5;
        }
        .order-workflow-v2-root .quad-point-label {
          fill: #162019;
          font-size: 42px;
          font-weight: 900;
          paint-order: stroke;
          stroke: #fffdf7;
          stroke-width: 8;
        }
        .order-workflow-v2-root .header-axis-canvas-wrap {
          background: #ffffff;
          border: 1px solid #ddd5c2;
          border-radius: 16px;
          max-height: 76vh;
          overflow: auto;
        }
        .order-workflow-v2-root .header-axis-timeout-control {
          align-items: center;
          background: rgba(255, 255, 255, 0.78);
          border: 1px solid rgba(54, 82, 68, 0.14);
          border-radius: 999px;
          color: #526258;
          display: inline-flex;
          font-size: 12px;
          font-weight: 800;
          gap: 6px;
          padding: 6px 10px;
        }
        .order-workflow-v2-root .header-axis-timeout-control input,
        .order-workflow-v2-root .header-axis-timeout-control .workflow-ordinary-control.MuiInputBase-root {
          background: #fffdf7;
          border: 1px solid #d8cdb6;
          border-radius: 10px;
          color: #1c2822;
          font-size: 13px;
          font-weight: 900;
          padding: 6px 8px;
          width: 76px;
        }
        .order-workflow-v2-root .header-axis-canvas {
          min-width: 1120px;
          position: relative;
          width: 100%;
        }
        .order-workflow-v2-root .header-axis-canvas img {
          display: block;
          width: 100%;
        }
        .order-workflow-v2-root .header-axis-canvas svg {
          cursor: ew-resize;
          inset: 0;
          position: absolute;
          width: 100%;
          height: 100%;
          touch-action: none;
        }
        .order-workflow-v2-root .header-axis-line {
          stroke: rgba(45, 65, 80, 0.45);
          stroke-width: 2;
          cursor: ew-resize;
        }
        .order-workflow-v2-root .header-axis-line.selected {
          stroke: rgba(0, 104, 255, 0.92);
          stroke-width: 7;
        }
        .order-workflow-v2-root .header-axis-point {
          cursor: ew-resize;
          fill: #475569;
          stroke: #fff;
          stroke-width: 3;
        }
        .order-workflow-v2-root .header-axis-point.selected {
          fill: #0068ff;
          stroke: #fff;
          stroke-width: 5;
        }
        .order-workflow-v2-root .header-axis-label {
          fill: #1c2822;
          font-size: 18px;
          font-weight: 900;
          paint-order: stroke;
          stroke: #fffdf7;
          stroke-width: 5;
        }
        .order-workflow-v2-root .header-axis-label.selected {
          fill: #0068ff;
        }
        .order-workflow-v2-root .row-axis-canvas-wrap {
          background: #ffffff;
          border: 1px solid #ddd5c2;
          border-radius: 16px;
          max-height: 76vh;
          overflow: auto;
        }
        .order-workflow-v2-root .row-axis-canvas {
          min-width: 1120px;
          position: relative;
          width: 100%;
        }
        .order-workflow-v2-root .row-axis-canvas img {
          display: block;
          width: 100%;
        }
        .order-workflow-v2-root .row-axis-canvas svg {
          cursor: ns-resize;
          inset: 0;
          position: absolute;
          width: 100%;
          height: 100%;
          touch-action: none;
        }
        .order-workflow-v2-root .row-axis-line {
          stroke: rgba(45, 65, 80, 0.45);
          stroke-width: 2;
          cursor: ns-resize;
        }
        .order-workflow-v2-root .row-axis-line.selected {
          stroke: rgba(0, 104, 255, 0.92);
          stroke-width: 7;
        }
        .order-workflow-v2-root .row-axis-point {
          cursor: ns-resize;
          fill: #475569;
          stroke: #fff;
          stroke-width: 3;
        }
        .order-workflow-v2-root .row-axis-point.selected {
          fill: #0068ff;
          stroke: #fff;
          stroke-width: 5;
        }
        .order-workflow-v2-root .row-axis-label {
          fill: #1c2822;
          font-size: 18px;
          font-weight: 900;
          paint-order: stroke;
          stroke: #fffdf7;
          stroke-width: 5;
        }
        .order-workflow-v2-root .row-axis-label.selected {
          fill: #0068ff;
        }
        .order-workflow-v2-root .ocr-result-list {
          display: grid;
          gap: 12px;
          margin-top: 16px;
        }
        .order-workflow-v2-root .ocr-card {
          align-items: flex-start;
          background: #fffdf7;
          border: 1px solid #ddd5c2;
          border-radius: 14px;
          display: flex;
          gap: 16px;
          justify-content: space-between;
          padding: 14px;
        }
        .order-workflow-v2-root .ocr-card.selected {
          border-color: #2f7d52;
          box-shadow: inset 4px 0 0 #2f7d52;
        }
        .order-workflow-v2-root .ocr-card-body {
          display: grid;
          gap: 12px;
          grid-template-columns: minmax(220px, 0.34fr) minmax(680px, 1fr);
          min-width: 0;
          flex: 1;
        }
        .order-workflow-v2-root .ocr-overlay-preview-card {
          background: #ffffff;
          border: 1px solid rgba(25, 32, 30, 0.1);
          border-radius: 14px;
          overflow: hidden;
        }
        .order-workflow-v2-root .preview-header {
          align-items: center;
          border-bottom: 1px solid #e5dece;
          display: flex;
          justify-content: space-between;
          gap: 12px;
          padding: 10px 12px;
        }
        .order-workflow-v2-root .preview-header-actions {
          align-items: center;
          display: flex;
          flex-wrap: wrap;
          gap: 8px;
          justify-content: flex-end;
        }
        .order-workflow-v2-root .preview-mode-toggle {
          background: #f3efe5;
          border: 1px solid #ded5c2;
          border-radius: 999px;
          display: inline-flex;
          gap: 2px;
          padding: 3px;
        }
        .order-workflow-v2-root .preview-mode-toggle button,
        .order-workflow-v2-root .preview-mode-toggle .workflow-ordinary-control {
          background: transparent;
          border: 0;
          border-radius: 999px;
          color: #516056;
          cursor: pointer;
          font-size: 12px;
          font-weight: 900;
          padding: 7px 10px;
        }
        .order-workflow-v2-root .preview-mode-toggle button.active,
        .order-workflow-v2-root .preview-mode-toggle .workflow-ordinary-control.active {
          background: #1b2a22;
          color: #fffdf7;
        }
        .order-workflow-v2-root .ocr-overlay-preview-image {
          background: #ffffff;
          display: block;
          max-height: 78vh;
          object-fit: contain;
          width: 100%;
        }
        .order-workflow-v2-root .ocr-overlay-preview-pdf {
          background: #fff;
          border: 0;
          display: block;
          height: 580px;
          width: 100%;
        }
        .order-workflow-v2-root .digest {
          color: #8a826e;
          font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
          font-size: 11px;
          margin: 6px 0 0;
          word-break: break-all;
        }
        .order-workflow-v2-root pre {
          background: #162019;
          border-radius: 14px;
          color: #e9f1e7;
          font-size: 12px;
          max-height: 360px;
          overflow: auto;
          padding: 14px;
        }
        @media (max-width: 980px) {
        .order-workflow-v2-root .hero,
        .order-workflow-v2-root .state-panel {
            display: block;
          }
        .order-workflow-v2-root .step-nav,
        .order-workflow-v2-root .form-grid,
        .order-workflow-v2-root .step1-control-grid,
        .order-workflow-v2-root .step3-workspace.side-by-side,
        .order-workflow-v2-root .quad-review-summary,
        .order-workflow-v2-root .ocr-card-body {
            grid-template-columns: 1fr;
          }
        .order-workflow-v2-root .step3-overlay-image {
            min-width: 720px;
          }
        .order-workflow-v2-root .panel,
        .order-workflow-v2-root .notice {
            margin-left: 16px;
            margin-right: 16px;
          }
        }
        .order-workflow-v2-root .fax-dialog { width: min(900px, 94vw); max-height: 88vh; border: 0; border-radius: 14px; padding: 22px; color: inherit; }
        .order-workflow-v2-root .fax-dialog::backdrop { background: #10272166; }
        .order-workflow-v2-root .sheet-guide { justify-content: space-between; padding: 10px 16px; background: #e6f4ef; border-radius: 12px; }
        @media (min-width: 1200px) {
          .order-workflow-v2-root .step3-workspace.side-by-side { grid-template-columns: minmax(0, 44fr) minmax(0, 56fr); }
        }
        .order-workflow-v2-root .sheet-compact .sheet-table { width: 100%; }
        .order-workflow-v2-root .sheet-compact .sheet-table td .sheet-input-wrap { min-height: 0; }
        .order-workflow-v2-root .workflow-bag-groups .bag-calc-result-cell { white-space: normal; }
        .order-workflow-v2-root .workflow-navigation { margin: 0; }
        .order-workflow-v2-root .hero h1 { white-space: nowrap; }
        .order-workflow-v2-root .sheet-compact .sheet-table td { padding-block: 1px; }
        .order-workflow-v2-root .sheet-compact .sheet-table td input { height: 19px; min-height: 0; padding-block: 0; }
        .order-workflow-v2-root .workflow-bag-groups { display: block; }
        .order-workflow-v2-root .workflow-bag-groups .date-group { max-width: none; width: 100%; margin-bottom: 12px; }
        .order-workflow-v2-root .workflow-bag-groups .table-wrap { max-height: none; }
        .order-workflow-v2-root .workflow-bag-groups .bag-calc-breakdown { white-space: normal; }
        .order-workflow-v2-root .order-identity,
        .order-workflow-v2-root .next-actions {
          display: flex;
          flex-wrap: wrap;
          align-items: center;
          gap: 10px 18px;
        }
        .order-workflow-v2-root .order-identity { color: #50665f; font-size: 14px; }
        .order-workflow-v2-root .order-identity strong { font-size: 17px; color: #183f35; }
        .order-workflow-v2-root .state-panel-main { min-width: 0; }
        .order-workflow-v2-root .state-panel-main h2 { margin: 16px 0 8px; }
        .order-workflow-v2-root .state-panel .notice { margin: 8px 0 0; overflow-x: auto; }
        .order-workflow-v2-root .state-panel .notice ul { padding-left: 20px; font-size: 17px; }
        .order-workflow-v2-root .task-prompt { display: block; font-size: 19px; line-height: 1.5; }
        .order-workflow-v2-root .task-caption {
          display: block;
          margin-bottom: 5px;
          color: #206353;
          font-size: 13px;
          font-weight: 700;
        }
        .order-workflow-v2-root .task-action,
        .order-workflow-v2-root .task-primary .MuiButton-root {
          cursor: pointer;
          border: 0;
          border-radius: 9px;
          background: #145948;
          color: white;
          padding: 11px 18px;
          font: inherit;
          font-weight: 700;
        }
        .order-workflow-v2-root .task-action:disabled,
        .order-workflow-v2-root .task-primary .MuiButton-root:disabled { opacity: .55; cursor: default; }
        .order-workflow-v2-root .work-details > summary,
        .order-workflow-v2-root .notice > details > summary {
          padding: 8px 0;
          cursor: pointer;
          font-size: 14px;
          font-weight: 600;
          color: #365f56;
        }
        .order-workflow-v2-root .work-details[open] { min-width: 0; max-width: 100%; }
        .order-workflow-v2-root .order-info[open] { grid-column: 1 / -1; }
        .order-workflow-v2-root .order-info .state-actions { flex-direction: row; flex-wrap: wrap; }
        .order-workflow-v2-root .step3-top-actions-left:has(details[open]) { flex-wrap: wrap; }
        .order-workflow-v2-root .step3-top-actions-left details[open] { flex-basis: 100%; }
        @media (max-width: 820px) {
          .order-workflow-v2-root .state-panel { grid-template-columns: minmax(0, 1fr); gap: 4px; }
          .order-workflow-v2-root .next-task { flex-wrap: wrap; }
        }
        .order-workflow-v2-root .next-task { background:#e6f4ef; align-items:center; padding:14px; border-radius:12px; flex-wrap:wrap; }
        .order-workflow-v2-root .confirm-selection { display:flex; gap:18px; font-size:20px; color:#114e42; flex-wrap:wrap; }
        .order-workflow-v2-root .state-panel:not(:has(.state-panel-main > *)):not(:has(.order-info[open])) { display:flex; justify-content:flex-end; padding:0 14px; background:transparent; box-shadow:none; border:0; }
        .order-workflow-v2-root .step3-overlay-canvas { margin:auto; max-height:none; }
        .order-workflow-v2-root .step3-overlay-canvas > div,
        .order-workflow-v2-root .step3-overlay-canvas .step3-overlay-image { min-width:0 !important; width:100%; }
        .order-workflow-v2-root .step3-overlay-canvas .step3-overlay-pdf { min-width:0; min-height:0; height:var(--fax-height,70vh); }
        @media (min-width:960px) {
          main.order-workflow-v2-root.page { display:flex; flex-direction:column; gap:6px; padding-top:6px; }
          .order-workflow-v2-root .hero { min-height:0; height:40px; margin:0; padding-block:0; }
          .order-workflow-v2-root .hero h1 { font-size:20px; }
          .order-workflow-v2-root .panel { margin-block:0; }
          .order-workflow-v2-root .step3-panel { padding:10px; }
          .order-workflow-v2-root .state-panel:not(:has(.state-panel-main > *)):not(:has(.order-info[open])) { position:absolute; top:6px; right:24px; }
          main.order-workflow-v2-root.page { position:relative; }
          .order-workflow-v2-root .workflow-navigation { margin:0 36px; }
          .order-workflow-v2-root .notice.success { margin:0 36px; padding:4px 12px; }
          .order-workflow-v2-root .anomaly-review-panel.ok { margin:0; padding:4px 12px; }
          .order-workflow-v2-root .anomaly-review-panel.ok .subtle { display:none; }
          .order-workflow-v2-root .anomaly-review-panel:not(.ok) { max-height:18vh; overflow:auto; }
          .order-workflow-v2-root .step3-panel .sheet-table-wrap { margin-top:4px; }
          .order-workflow-v2-root .step3-workspace.side-by-side { grid-template-columns:minmax(0,48fr) minmax(0,52fr); margin-top:8px; gap:12px; }
          .order-workflow-v2-root .side-by-side .sheet-compact { max-height:none; }
          .order-workflow-v2-root .side-by-side .sheet-compact .sheet-table :is(td,th,input,.sheet-input-wrap) { min-height:0; height:15px; line-height:14px; padding-block:0; font-size:13px; }
        }
      `}</style>;
}
