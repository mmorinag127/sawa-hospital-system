export type BusinessProgress = {
  state:"source"|"question"|"review"|"working"|"checking"|"budget_paused"|"completed"|"archived";
  title:string;
  message:string;
  next_action:string;
  deliverables?:string[];
  block_id?:number;
  menu_names?:string[];
  issues?:Array<{kind:"menu"|"garnish"|"quantity"|"validation";target:string;reason:string}>;
};

export const businessLabels:Record<BusinessProgress["state"],string> = {
  source:"原本の添付待ち",question:"回答待ち",review:"内容の確認待ち",working:"作業中",
  checking:"処理未完了",budget_paused:"AI利用上限で停止中",completed:"完了",archived:"過去の記録",
};

// Older API responses may be retained while a new revision is rolling out.
// They can display a record, but can never grant a new execution or approval.
export function businessProgress(run:{business?:BusinessProgress;status:string;pending_question?:unknown;task_review?:{state:string}}):BusinessProgress {
  if(run.business)return run.business;
  if(run.status==="completed")return {state:"completed",title:"作業が完了しました",message:"作業結果を確認できます。",next_action:"outputs"};
  return {state:"checking",title:"作業の内容を確認しています",message:"作業一覧から最新の状態を確認してください。同じ依頼の再送は不要です。",next_action:"none"};
}
