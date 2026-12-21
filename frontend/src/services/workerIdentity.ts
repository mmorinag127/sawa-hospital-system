// Only called on the server. The destination comes from the deployment, never the request.
export async function workerIdentity(target: string): Promise<Record<string, string>> {
  if (!/^https:\/\/worker-(stg|prod)-avlnzjjrca-dt\.a\.run\.app$/.test(target)) {
    throw new Error("invalid_worker_audience");
  }
  return serviceIdentity(target);
}

export async function agentIdentity(target: string, worker: string): Promise<Record<string, string>> {
  const environment = /^https:\/\/worker-(stg|prod)-avlnzjjrca-dt\.a\.run\.app$/.exec(worker)?.[1];
  if (!environment || target !== `https://agent-${environment}-avlnzjjrca-dt.a.run.app`) {
    throw new Error("invalid_agent_audience");
  }
  return serviceIdentity(target);
}

async function serviceIdentity(target: string): Promise<Record<string, string>> {
  const endpoint = new URL("http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/identity");
  endpoint.searchParams.set("audience", target);
  const response = await fetch(endpoint, {
    headers: { "Metadata-Flavor": "Google" },
    redirect: "error", cache: "no-store", signal: AbortSignal.timeout(3000),
  });
  if (!response.ok || response.headers.get("Metadata-Flavor") !== "Google") {
    throw new Error("worker_identity_unavailable");
  }
  const token = (await response.text()).trim();
  if (!/^[\w-]+\.[\w-]+\.[\w-]+$/.test(token)) throw new Error("invalid_worker_identity");
  return { "x-serverless-authorization": "Bearer " + token };
}
