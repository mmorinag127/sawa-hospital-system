import { useState } from "react";
import { apiClient } from "../../../services/apiClient";
import type { WorkflowV2 } from "../../orders/workflowTypes";

export function FaxTemplateReview({workflow, disabled}: {workflow: WorkflowV2; disabled: boolean}) {
  const [selected, setSelected] = useState<Record<number, number>>({});
  const [sameFacility, setSameFacility] = useState(false);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const job = workflow.ocr_job;
  const proposal = job?.fax_template_proposal;
  if (!proposal || !job?.ocr_job_id || proposal.facility_id !== workflow.facility_id) {
    return job?.fax_cost_notice ? <p role="alert">FAXのAI利用料に異常があります。管理者は処理履歴を確認してください。</p> : null;
  }
  const labels = proposal.registered.map(path => path.join(" ＞ "));
  const printed = proposal.observed.map(path => path.join(" ＞ "));
  const targets = printed.map((label, i) => selected[i] ?? (label === labels[i] ? i : -1));
  const manual = printed.length !== labels.length || printed.some(label => !label)
    || new Set(printed).size !== printed.length;
  const duplicate = targets.some((v,i) => v >= 0 && targets.indexOf(v) !== i);
  const blocked = manual || duplicate || targets.includes(-1) || (!proposal.facility_matches && !sameFacility);
  const approve = async () => {
    if (pending || disabled || blocked || !workflow.revision || !window.confirm("この様式の列の対応を施設マスタに保存し、今回と次回以降の読取に使います。承認しますか？")) return;
    setPending(true);
    setError("");
    try {
      await apiClient.post(`/orders/${encodeURIComponent(workflow.order_id)}/workflow-v2/fax-template-approval`,
        {approved: true, targets, confirmed_facility: proposal.facility_id, job_id: job.ocr_job_id, proposal_digest: proposal.digest},
        {headers: {"If-Match": String(workflow.revision)}});
      setError("対応を保存しました。Step1でOCRを再実行してください。");
    } catch {
      setError("変更の適用を確認できません。施設の版と注文を再読込し、対象週・原本・列の対応を確認してください。");
      setPending(false);
    }
  };
  return <section className="notice warning" aria-label="FAXの列定義の確認">
    <strong>FAXの施設名・見出しを確認してください</strong>
    {job.fax_cost_notice && <p role="alert">FAXのAI利用料に異常があります。管理者は処理履歴を確認してください。</p>}
    <p>登録施設は「{proposal.registered_facility}」、原本の読取結果は「{proposal.printed_facility}」です。</p>
    {!proposal.facility_matches && <label><input type="checkbox" checked={sameFacility}
      onChange={event => setSameFacility(event.target.checked)} />原本と照合し、同じ施設であることを確認しました</label>}
    <table><thead><tr><th>列</th><th>FAXの見出し</th><th>注文シートの割当先</th></tr></thead>
      <tbody>{printed.map((label,i) => <tr key={i}><td>{i+1}</td><td>{label}</td>
        <td><select aria-label={String(i+1)+"列目の割当先"} value={targets[i]}
          onChange={event => setSelected({...selected,[i]:Number(event.target.value)})}>
          <option value={-1}>選択してください</option>
          {labels.map((name,j) => (i === j || (proposal.roles[i] === "quantity" && proposal.roles[j] === "quantity"))
            && <option key={j} value={j}>{j+1}列目　{name}</option>)}
        </select></td></tr>)}</tbody></table>
    {duplicate && <p role="alert">同じ割当先が重複しています。各列を一度ずつ選択してください。</p>}
    {manual ? <p>列数が異なるか、見出しが空欄・重複しています。施設設定で列を確認し、OCRを再実行してください。</p> :
      <button type="button" disabled={pending || disabled || blocked || !workflow.revision} onClick={approve}>この様式の対応を承認して保存</button>}
    <a href={`/facilities/${encodeURIComponent(proposal.facility_id)}`}>施設設定を確認</a>
    {error && <p role="alert">{error}</p>}
  </section>;
}
