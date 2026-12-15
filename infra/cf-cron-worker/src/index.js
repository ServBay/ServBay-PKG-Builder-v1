const GITHUB_API_BASE = "https://api.github.com";
const MAX_ATTEMPTS = 3;

function buildDispatchSpec(cron, env) {
  const checkUpdatesCron = env.CRON_CHECK_UPDATES || "0 18 * * *";
  const linuxWinCron = env.CRON_LINUX_WIN || "30 19 * * *";

  if (cron === checkUpdatesCron) {
    return {
      workflow: "check-updates.yml",
      inputs: {
        runtime_version: "all",
        target: "all",
        continue_build: "true",
        upload_dry_run: "false",
        pending_only: "false",
        full_rebuild: "false",
      },
    };
  }

  if (cron === linuxWinCron) {
    return {
      workflow: "check-updates-v2-linux-win-arm64.yml",
      inputs: {
        scope: "all",
        dry_run: "false",
        max_dispatches: String(env.MAX_DISPATCHES || "30"),
      },
    };
  }

  return null;
}

async function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function dispatchWorkflow(env, spec) {
  const repo = env.GITHUB_REPO || "ServBay/ServBay-PKG-Builder-v1";
  const ref = env.GITHUB_REF || "main";
  const token = (env.GITHUB_TOKEN || "").trim();

  if (!token) {
    throw new Error("Missing required Worker secret: GITHUB_TOKEN");
  }

  const url = `${GITHUB_API_BASE}/repos/${repo}/actions/workflows/${encodeURIComponent(spec.workflow)}/dispatches`;
  const payload = JSON.stringify({ ref, inputs: spec.inputs });

  let lastError = null;
  for (let attempt = 1; attempt <= MAX_ATTEMPTS; attempt++) {
    try {
      const resp = await fetch(url, {
        method: "POST",
        headers: {
          Authorization: `Bearer ${token}`,
          Accept: "application/vnd.github+json",
          "X-GitHub-Api-Version": "2022-11-28",
          "User-Agent": "servbay-pkg-cron-dispatcher/1.0",
          "Content-Type": "application/json",
        },
        body: payload,
      });

      if (resp.status === 204) {
        return { ok: true, status: resp.status, attempt, url };
      }

      const body = await resp.text();
      const msg = `GitHub dispatch failed (attempt ${attempt}/${MAX_ATTEMPTS}, status=${resp.status}): ${body.slice(0, 500)}`;
      if (resp.status >= 500 && attempt < MAX_ATTEMPTS) {
        console.warn(JSON.stringify({ event: "dispatch_retry", workflow: spec.workflow, attempt, status: resp.status }));
        await sleep(attempt * 1500);
        lastError = new Error(msg);
        continue;
      }
      throw new Error(msg);
    } catch (err) {
      lastError = err;
      if (attempt < MAX_ATTEMPTS && !(err instanceof Error && err.message.includes("status=4"))) {
        console.warn(JSON.stringify({ event: "dispatch_retry_err", workflow: spec.workflow, attempt, error: String(err) }));
        await sleep(attempt * 1500);
        continue;
      }
      throw err;
    }
  }

  throw lastError || new Error("GitHub dispatch failed after retries");
}

export default {
  async fetch() {
    return new Response("Not Found", { status: 404 });
  },

  async scheduled(controller, env, ctx) {
    const startedAt = new Date().toISOString();
    const spec = buildDispatchSpec(controller.cron, env);

    if (!spec) {
      const errMsg = `Unrecognized cron expression: ${controller.cron}`;
      console.error(JSON.stringify({ event: "cron_unrecognized", cron: controller.cron, startedAt }));
      throw new Error(errMsg);
    }

    const work = (async () => {
      const result = await dispatchWorkflow(env, spec);
      console.log(
        JSON.stringify({
          event: "dispatch_success",
          cron: controller.cron,
          scheduledTime: new Date(controller.scheduledTime).toISOString(),
          startedAt,
          workflow: spec.workflow,
          inputs: spec.inputs,
          status: result.status,
          attempt: result.attempt,
        })
      );
    })();

    ctx.waitUntil(work);
    await work;
  },
};
