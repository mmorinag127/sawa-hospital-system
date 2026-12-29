import { useEffect, useRef, useState } from "react";
import { apiClient } from "../../../services/apiClient";
import type { WorkflowV2 } from "../../orders/workflowTypes";

export function FaxTemplateReview({workflow, disabled, refresh}: {workflow: WorkflowV2; disabled: boolean; refresh: () => Promise<unknown>}) {
  const [selected, setSelected] = useState<Record<number, number>>({});
  const [sameFacility, setSameFacility] = useState(false);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const job = workflow.ocr_job;
  const proposal = job?.fax_template_proposal;
  const missing = !proposal || !job?.ocr_job_id || proposal.facility_id !== workflow.facility_id;
  const requested = useRef(false);
  const reload = async () => {
    setError("");
    setPending(true);
    try { await refresh(); }
    catch { setError("変更案を取得できませんでした。通信状態を確認して再取得してください。"); }
    finally { setPending(false); }
  };
  useEffect(() => {
    if (missing && !requested.current) {
      requested.current = true;
      void reload();
    }
  }, [missing, refresh]);
  if (missing) return <section role="status">
    <p>FAXの変更案を表示できません。保存済みの結果を再取得してください。OCRの再実行は不要です。</p>
    <button type="button" disabled={pending} onClick={reload}>{pending ? "取得中…" : "変更案を再取得"}</button>
    {error && <p role="alert">{error}</p>}
  </section>;
  if (!proposal.source) return <section className="notice warning">
    <strong>旧版で読み取ったため、数量が保存されていません。</strong>
    {proposal.observed.map((path, i) => path.join(" ＞ ") !== proposal.registered[i]?.join(" ＞ ") &&
      <p key={i}>{i+1}列目　{proposal.registered[i]?.join(" ＞ ")} → {path.join(" ＞ ")}</p>)}
    <p>Step1で「FAXを読み取る」を一度実行してください。その後、見出しの変更を承認すると、保存した数量で続行します。</p>
  </section>;
  const labels = proposal.registered.map(path => path.join(" ＞ "));
  const printed = proposal.observed.map(path => path.join(" ＞ "));
  const targets = printed.map((label, i) => selected[i] ?? (label === labels[i] ? i : -1));
  const manual = printed.length !== labels.length || printed.some(label => !label)
    || new Set(printed).size !== printed.length;
  const duplicate = targets.some((v,i) => v >= 0 && targets.indexOf(v) !== i);
  const blocked = manual || duplicate || targets.includes(-1) || (!proposal.facility_matches && !sameFacility);
  const changes = printed.flatMap((label, i) => label === labels[i] ? [] : [i]);
  const canAdopt = !manual && proposal.facility_matches && changes.length > 0 &&
    changes.every(i => proposal.roles[i] === "quantity" && !labels.includes(printed[i]));
  const approve = async (adoptHeaders: boolean) => {
    if (pending || disabled || (adoptHeaders ? !canAdopt : blocked) || !workflow.revision) return;
    setPending(true);
    setError("");
    try {
      await apiClient.post(`/orders/${encodeURIComponent(workflow.order_id)}/workflow-v2/fax-template-approval`,
        {approved: true, adopt_headers: adoptHeaders, targets: adoptHeaders ? printed.map((_, i) => i) : targets, confirmed_facility: proposal.facility_id, job_id: job.ocr_job_id, proposal_digest: proposal.digest},
        {headers: {"If-Match": String(workflow.revision)}});
      setError("施設マスタに保存しました。処理を続けます。");
      window.location.reload();
    } catch {
      setError("変更の適用を確認できません。施設の版と注文を再読込し、対象週・原本・列の対応を確認してください。");
      setPending(false);
    }
  };
  return <section className="notice warning" aria-label="FAXの列定義の確認">
    <strong>原本と次の変更内容を照合してください</strong>
    {disabled && <p>編集内容を保存し、読み取り時と同じFAXを選択してから承認してください。</p>}
    {job.fax_cost_notice && <p role="alert">FAXのAI利用料に異常があります。管理者は処理履歴を確認してください。</p>}
    {!proposal.facility_matches && <p>登録施設は「{proposal.registered_facility}」、原本の読取結果は「{proposal.printed_facility}」です。</p>}
    {!proposal.facility_matches && <label><input type="checkbox" checked={sameFacility}
      onChange={event => setSameFacility(event.target.checked)} />原本と照合し、同じ施設であることを確認しました</label>}
    {canAdopt && <>
      <ul>{changes.map(i => <li key={i}>{i+1}列目　{labels[i]} → <strong>{printed[i]}</strong></li>)}</ul>
      <p>承認すると今回と次回以降の同じ様式に適用されます。</p>
      <button className="task-action" type="button" disabled={pending || disabled || !workflow.revision}
        onClick={() => approve(true)}>見出しの変更を承認して続行</button>
    </>}
    <details open={!canAdopt}><summary>既存の列に割り当てる</summary>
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
      <button type="button" disabled={pending || disabled || blocked || !workflow.revision} onClick={() => approve(false)}>既存列への割り当てを承認して続行</button>}
    </details>
    <a href={`/facilities/${encodeURIComponent(proposal.facility_id)}`}>施設設定を確認</a>
    {error && <p role="alert">{error}</p>}
  </section>;
}
