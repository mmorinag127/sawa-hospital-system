import { apiClient } from "./apiClient";
import { browserSessionKey } from "./browserSession";
import type { AxiosResponse } from "axios";

let started: { url:string; session:string; response:Promise<AxiosResponse> } | undefined;

// Only share the in-flight read from the current navigation, never a saved result.
export function startOrderRead(id:string) {
  const url = `/orders/${id}/workflow-v2/display?scope=initial`;
  const session = browserSessionKey();
  if (!session || (started?.session === session && started.url === url)) return;
  const response = apiClient.get(url, {timeout:30000});
  started = {url, session, response};
  const clear = () => { if (started?.response === response) started = undefined; };
  response.then(clear, clear);
  setTimeout(clear, 2500);
}

export function takeOrderRead(url:string) {
  const pending = started;
  started = undefined;
  return pending?.url === url && pending.session === browserSessionKey() ? pending.response : undefined;
}
