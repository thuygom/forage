import { spawn } from "node:child_process";
import { constants } from "node:fs";
import { access, mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import type { Readable, Writable } from "node:stream";

type Space = {
  id: number;
  name: string;
  taskId: string;
  contextId: string;
  ownership: string;
  active?: string;
};
type Frame = {
  id: string;
  session: string;
  nodes: any[];
  parent?: Frame;
  owner?: number;
  clip?: any;
};

function failure(message: string, code = "EGO_OPERATION_FAILED"): Error {
  return Object.assign(new Error(message), { error_code: code });
}

/** This server's replacement for the proprietary globalThis.ego bindings. */
export async function startLinuxBrowser({
  executablePath,
  signal,
}: {
  executablePath: string;
  signal?: AbortSignal;
}) {
  signal?.throwIfAborted();
  await access(executablePath, constants.X_OK);
  signal?.throwIfAborted();
  const profileDir = await mkdtemp(join(tmpdir(), "ego-linux-"));
  const child = spawn(
    executablePath,
    [
      "--headless=new",
      "--remote-debugging-pipe",
      `--user-data-dir=${profileDir}`,
      "--no-first-run",
      "--no-default-browser-check",
      "--disable-dev-shm-usage",
      "--window-size=1280,900",
      ...(process.getuid?.() === 0 ? ["--no-sandbox"] : []),
      "about:blank",
    ],
    { detached: true, stdio: ["ignore", "ignore", "pipe", "pipe", "pipe"] },
  );
  const input = child.stdio[3] as Writable;
  const output = child.stdio[4] as Readable;
  let nextId = 0;
  let nextSpaceId = 0;
  let selected: number;
  let stopped = false;
  let stderr = "";
  let closePromise: Promise<void> | undefined;
  const spaces = new Map<number, Space>();
  const sessions = new Map<string, string>();
  const pending = new Map<
    number,
    {
      resolve: (value: any) => void;
      reject: (error: Error) => void;
      timer?: NodeJS.Timeout;
    }
  >();
  const rejectPending = (error: Error) => {
    stopped = true;
    for (const item of pending.values()) {
      clearTimeout(item.timer);
      item.reject(error);
    }
    pending.clear();
  };
  child.stderr.on("data", (chunk) => {
    stderr = (stderr + chunk).slice(-4000);
  });
  child.on("error", rejectPending);
  input.on("error", rejectPending);
  child.on("exit", (code, signal) =>
    rejectPending(
      failure(
        `Chromium exited (${signal || code}): ${stderr}`,
        "EGO_BROWSER_UNAVAILABLE",
      ),
    ),
  );
  const exited = new Promise<void>((resolve) =>
    child.once("close", () => resolve()),
  );
  let buffer = "";
  output.setEncoding("utf8");
  output.on("data", (chunk) => {
    buffer += chunk;
    let boundary: number;
    while ((boundary = buffer.indexOf("\0")) !== -1) {
      const raw = buffer.slice(0, boundary);
      buffer = buffer.slice(boundary + 1);
      if (!raw) continue;
      let message: any;
      try {
        message = JSON.parse(raw);
      } catch {
        rejectPending(failure("Invalid Chromium CDP response"));
        return;
      }
      const waiter = pending.get(message.id);
      if (waiter) {
        pending.delete(message.id);
        clearTimeout(waiter.timer);
        if (message.error)
          waiter.reject(
            Object.assign(new Error(message.error.message), {
              code: message.error.code,
            }),
          );
        else waiter.resolve(message.result);
      } else if (!message.id) {
        if (message.method === "Target.detachedFromTarget") {
          for (const [targetId, sessionId] of sessions) {
            if (sessionId === message.params?.sessionId)
              sessions.delete(targetId);
          }
        } else if (message.method === "Target.targetDestroyed") {
          sessions.delete(message.params?.targetId);
        }
        ego.onCDPMessage?.(raw);
      }
    }
  });

  function call(
    method: string,
    params: any = {},
    sessionId?: string,
    timeout = 15000,
  ): Promise<any> {
    if (stopped)
      return Promise.reject(
        failure("Chromium connection is closed", "EGO_BROWSER_UNAVAILABLE"),
      );
    const id = ++nextId;
    return new Promise((resolve, reject) => {
      const timer =
        timeout > 0
          ? setTimeout(() => {
              pending.delete(id);
              reject(failure(`CDP ${method} timed out`));
            }, timeout)
          : undefined;
      pending.set(id, { resolve, reject, timer });
      input.write(
        JSON.stringify({
          id,
          method,
          params,
          ...(sessionId ? { sessionId } : {}),
        }) + "\0",
      );
    });
  }
  function current(requireAgent = true): Space {
    const space = spaces.get(selected);
    if (!space)
      throw failure("Task space not selected", "EGO_TASK_SPACE_NOT_SELECTED");
    if (requireAgent && space.ownership !== "agent")
      throw failure("manual_takeover", "EGO_TASK_SPACE_USER_IN_CONTROL");
    return space;
  }
  async function targets(space: Space) {
    const { targetInfos } = await call("Target.getTargets");
    return targetInfos.filter(
      (target) => target.browserContextId === space.contextId,
    );
  }
  async function session(targetId: string) {
    if (!sessions.has(targetId)) {
      const attached = await call("Target.attachToTarget", {
        targetId,
        flatten: true,
      });
      sessions.set(targetId, attached.sessionId);
    }
    return sessions.get(targetId)!;
  }
  function descriptor(space: Space) {
    const { contextId, active, ...value } = space;
    return {
      ...value,
      createdBy: "agent",
      profileId: "isolated",
      profileName: "Isolated Chromium",
    };
  }
  const ego: Record<string, any> = {
    onCDPMessage: undefined,
    onSendCDPMessageError: undefined,
    async listProfiles() {
      return {
        profiles: [
          { id: "isolated", name: "Isolated Chromium", isDefault: true },
        ],
      };
    },
    async listTaskSpaces() {
      return { taskSpaces: [...spaces.values()].map(descriptor) };
    },
    useTaskSpace(id: number) {
      if (!Number.isSafeInteger(id) || !spaces.has(id))
        throw failure("Task space not found", "EGO_TASK_SPACE_NOT_FOUND");
      selected = id;
      return id;
    },
    async createTaskSpace(name: string, profileId?: string) {
      if (typeof name !== "string" || !name.trim())
        throw failure("Task name is required", "EGO_INVALID_ARGUMENT");
      if (profileId && !["default", "isolated"].includes(profileId))
        throw failure("Profile not found", "EGO_PROFILE_NOT_FOUND");
      if ([...spaces.values()].some((space) => space.name === name))
        throw failure(
          "Task name is already in use",
          "EGO_TASK_SPACE_NAME_IN_USE",
        );
      const { browserContextId } = await call("Target.createBrowserContext", {
        disposeOnDetach: true,
      });
      const space: Space = {
        id: ++nextSpaceId,
        name,
        taskId: name,
        contextId: browserContextId,
        ownership: "agent",
      };
      spaces.set(space.id, space);
      selected = space.id;
      try {
        space.active = (
          await call("Target.createTarget", {
            url: "about:blank",
            browserContextId,
          })
        ).targetId;
      } catch (error) {
        await call("Target.disposeBrowserContext", { browserContextId }).catch(
          () => {},
        );
        spaces.delete(space.id);
        throw error;
      }
      return descriptor(space);
    },
    async claimTaskSpace(id: number, name?: string) {
      ego.useTaskSpace(id);
      const space = current(false);
      if (name) {
        space.name = name;
        space.taskId = name;
      }
      space.ownership = "agent";
      return descriptor(space);
    },
    async createTab(url: string) {
      const space = current();
      if (typeof url !== "string")
        throw failure("Tab URL must be a string", "EGO_INVALID_ARGUMENT");
      const result = await call("Target.createTarget", {
        url,
        browserContextId: space.contextId,
      });
      space.active = result.targetId;
      return result;
    },
    async listTabs() {
      const space = current();
      return {
        tabs: (await targets(space))
          .filter((tab) => tab.type === "page")
          .map((tab, index) => ({
            ...tab,
            index,
            active: tab.targetId === space.active,
          })),
      };
    },
    async closeTaskSpace() {
      const space = current();
      await call("Target.disposeBrowserContext", {
        browserContextId: space.contextId,
      });
      spaces.delete(space.id);
      return `${space.id} task space closed.`;
    },
    async completeTaskSpace() {
      const space = current();
      space.ownership = "user";
      return `${space.id} task space completed.`;
    },
    async handOffTaskSpace() {
      throw failure(
        "User handoff is unsupported in this headless console backend",
        "EGO_UNSUPPORTED_OPERATION",
      );
    },
    async takeOverTaskSpace() {
      const space = current(false);
      space.ownership = "agent";
      return `${space.id} taken over.`;
    },
    async setAgentTaskState(state: string) {
      if (typeof state !== "string")
        throw failure("Task state must be a string", "EGO_INVALID_ARGUMENT");
      return `${current().id} state updated.`;
    },
    async animationHighlightMouseToPosition() {
      current(); /* Headless host has no visual pointer overlay. */
    },
    sendCDPMessage(raw: string) {
      const message = JSON.parse(raw);
      let space: Space;
      try {
        space = current();
      } catch (error) {
        ego.onSendCDPMessageError?.(error.message, error.error_code);
        return;
      }
      const params = { ...message.params };
      if (message.method === "Target.createTarget")
        params.browserContextId = space.contextId;
      if (message.method === "Browser.setDownloadBehavior")
        params.browserContextId = space.contextId;
      // The SDK owns forwarded request deadlines; do not shorten Page timeouts.
      void call(message.method, params, message.sessionId, 0).then(
        (result) => {
          if (
            message.method === "Target.activateTarget" ||
            message.method === "Target.createTarget"
          )
            space.active = params.targetId || result.targetId;
          if (message.method === "Target.getTargets")
            result.targetInfos = result.targetInfos.filter(
              (target) => target.browserContextId === space.contextId,
            );
          ego.onCDPMessage?.(
            JSON.stringify({
              id: message.id,
              result,
              ...(message.sessionId ? { sessionId: message.sessionId } : {}),
            }),
          );
        },
        (error) => {
          ego.onCDPMessage?.(
            JSON.stringify({
              id: message.id,
              error: {
                code: Number.isInteger(error.code) ? error.code : -32000,
                message: `${message.method}: ${error.message}`,
              },
              ...(message.sessionId ? { sessionId: message.sessionId } : {}),
            }),
          );
        },
      );
    },
    async snapshot(options: any = {}) {
      const scope = options.scope || "full_page";
      if (!["full_page", "only_within_viewport", "subtree"].includes(scope))
        throw failure("Unsupported snapshot scope", "EGO_INVALID_ARGUMENT");
      const space = current();
      const allTargets = await targets(space);
      const active =
        allTargets.find((tab) => tab.targetId === space.active) ||
        allTargets.find((tab) => tab.type === "page");
      if (!active)
        throw failure("No active tab", "EGO_WEB_CONTENTS_UNAVAILABLE");
      const mainSession = await session(active.targetId);
      const frames: Frame[] = [];
      const seen = new Set<string>();
      async function collect(
        tree: any,
        parent?: Frame,
        parentSession = mainSession,
      ) {
        const id = tree.frame.id;
        if (seen.has(id)) return;
        seen.add(id);
        const oopif = allTargets.find(
          (target) => target.type === "iframe" && target.targetId === id,
        );
        const frameSession = oopif ? await session(id) : parentSession;
        const { nodes } = await call(
          "Accessibility.getFullAXTree",
          { frameId: id },
          frameSession,
        );
        const frame: Frame = { id, session: frameSession, nodes, parent };
        if (parent)
          frame.owner = (
            await call("DOM.getFrameOwner", { frameId: id }, parent.session)
          ).backendNodeId;
        frames.push(frame);
        if (oopif)
          tree = (await call("Page.getFrameTree", {}, frameSession)).frameTree;
        for (const childTree of tree.childFrames || [])
          await collect(childTree, frame, frameSession);
      }
      await collect(
        (await call("Page.getFrameTree", {}, mainSession)).frameTree,
      );
      // Out-of-process frames may be absent from their parent's Page frame tree.
      // TargetInfo.parentFrameId still links them to the owning page/frame.
      let discovered = true;
      while (discovered) {
        discovered = false;
        for (const target of allTargets) {
          if (target.type !== "iframe" || seen.has(target.targetId)) continue;
          const parent = frames.find(
            (frame) => frame.id === target.parentFrameId,
          );
          if (!parent) continue;
          const { frameTree } = await call(
            "Page.getFrameTree",
            {},
            await session(target.targetId),
          );
          await collect(frameTree, parent, parent.session);
          discovered = true;
        }
      }
      const refs: any[] = [];
      const lines = ["root"];
      const used = new Set<string>();
      let root: { frame: Frame; node: any } | undefined;
      if (scope === "subtree") {
        if (!Number.isSafeInteger(options.root) || options.root <= 0)
          throw failure(
            "Subtree requires a backend node id",
            "EGO_INVALID_ARGUMENT",
          );
        const matches = frames.flatMap((frame) =>
          frame.nodes
            .filter((node) => node.backendDOMNodeId === options.root)
            .map((node) => ({ frame, node })),
        );
        if (matches.length !== 1)
          throw failure(
            `Subtree root has ${matches.length} matches; take a new full snapshot`,
            "EGO_SNAPSHOT_FAILED",
          );
        root = matches[0];
      }
      async function rect(frame: Frame, backendNodeId: number) {
        const { object } = await call(
          "DOM.resolveNode",
          { backendNodeId, objectGroup: "ego-linux-snapshot" },
          frame.session,
        );
        const { result, exceptionDetails } = await call(
          "Runtime.callFunctionOn",
          {
            objectId: object.objectId,
            returnByValue: true,
            functionDeclaration: `function() {
            if (this.nodeType === 9) return {left:0,top:0,right:innerWidth,bottom:innerHeight};
            let r;
            if (this.nodeType === 3) { const range = document.createRange(); range.selectNodeContents(this); r=range.getBoundingClientRect(); }
            else r=this.getBoundingClientRect();
            let {left,top,right,bottom}=r;
            for(let p=this.parentElement;p;p=p.parentElement) {
              const s=getComputedStyle(p), b=p.getBoundingClientRect();
              if(/hidden|clip|scroll|auto/.test(s.overflowX)) {left=Math.max(left,b.left);right=Math.min(right,b.right);}
              if(/hidden|clip|scroll|auto/.test(s.overflowY)) {top=Math.max(top,b.top);bottom=Math.min(bottom,b.bottom);}
            }
            return {left,top,right,bottom,originX:r.left+(this.clientLeft||0),originY:r.top+(this.clientTop||0)};
          }`,
          },
          frame.session,
        );
        if (exceptionDetails)
          throw failure(
            "Unable to measure snapshot node",
            "EGO_SNAPSHOT_FAILED",
          );
        return result.value;
      }
      const intersects = (a, b) =>
        a &&
        b &&
        Math.min(a.right, b.right) > Math.max(a.left, b.left) &&
        Math.min(a.bottom, b.bottom) > Math.max(a.top, b.top);
      try {
        if (scope === "only_within_viewport") {
          for (const frame of frames) {
            if (!frame.parent) {
              const { result } = await call(
                "Runtime.evaluate",
                {
                  expression:
                    "({left:0,top:0,right:innerWidth,bottom:innerHeight})",
                  returnByValue: true,
                },
                frame.session,
              );
              frame.clip = result.value;
            } else {
              const bounds = await rect(frame.parent, frame.owner!);
              const clip = frame.parent.clip;
              frame.clip = {
                left: Math.max(bounds.left, clip.left) - bounds.originX,
                top: Math.max(bounds.top, clip.top) - bounds.originY,
                right: Math.min(bounds.right, clip.right) - bounds.originX,
                bottom: Math.min(bounds.bottom, clip.bottom) - bounds.originY,
              };
            }
          }
        }
        async function render(frame: Frame, node: any, depth: number) {
          const key = frame.id + ":" + node.nodeId;
          if (used.has(key)) return;
          used.add(key);
          const role = String(node.role?.value || "");
          const name = String(node.name?.value || "");
          const backendNodeId = node.backendDOMNodeId;
          const useful =
            !node.ignored &&
            role !== "InlineTextBox" &&
            role !== "RootWebArea" &&
            (name || !["none", "generic"].includes(role));
          let visible = true;
          if (scope === "only_within_viewport" && backendNodeId && useful)
            visible = intersects(await rect(frame, backendNodeId), frame.clip);
          const interactive =
            /button|link|textbox|checkbox|radio|combobox|listbox|slider|spinbutton|menuitem|tab|searchbox/.test(
              role,
            );
          const include =
            useful && visible && (!options.interactiveOnly || interactive);
          if (include) {
            const states = (node.properties || [])
              .filter((property) =>
                [
                  "checked",
                  "disabled",
                  "selected",
                  "expanded",
                  "pressed",
                  "readonly",
                  "required",
                ].includes(property.name),
              )
              .map((property) => ` ${property.name}=${property.value.value}`)
              .join("");
            // Chromium's AX values already mask passwords; never read DOM input values here.
            const value = node.value?.value;
            const valueText =
              typeof value === "string" || typeof value === "number"
                ? ` value=${JSON.stringify(value)}`
                : "";
            let metadata = "";
            if (Number.isSafeInteger(backendNodeId) && backendNodeId > 0) {
              const ref = {
                refId: refs.length + 1,
                backendNodeId,
                ...(frame.parent ? { frameId: frame.id } : {}),
                role,
                name,
              };
              refs.push(ref);
              metadata = ` [ref=${ref.refId}]`;
            }
            const label =
              role === "StaticText"
                ? "text"
                : role === "Iframe"
                  ? "iframe"
                  : role;
            lines.push(
              "  ".repeat(depth) +
                label +
                (name ? " " + JSON.stringify(name) : "") +
                states +
                valueText +
                metadata,
            );
          }
          for (const childId of node.childIds || []) {
            const childNode = frame.nodes.find(
              (candidate) => candidate.nodeId === childId,
            );
            if (childNode)
              await render(frame, childNode, depth + (include ? 1 : 0));
          }
          for (const childFrame of frames.filter(
            (child) => child.parent === frame && child.owner === backendNodeId,
          )) {
            if (
              scope === "only_within_viewport" &&
              !intersects(childFrame.clip, childFrame.clip)
            )
              continue;
            await render(childFrame, childFrame.nodes[0], depth + 1);
          }
        }
        await render(
          root?.frame || frames[0],
          root?.node || frames[0].nodes[0],
          1,
        );
        let content = lines.join("\n") + "\n";
        if (options.maxResultLength > 0)
          content = content.slice(0, options.maxResultLength);
        return { content, refs };
      } finally {
        await Promise.all(
          [...new Set(frames.map((frame) => frame.session))].map((id) =>
            call(
              "Runtime.releaseObjectGroup",
              { objectGroup: "ego-linux-snapshot" },
              id,
            ).catch(() => {}),
          ),
        );
      }
    },
  };

  function close(): Promise<void> {
    return (closePromise ||= (async () => {
      if (!stopped)
        await call("Browser.close", {}, undefined, 1000).catch(() => {});
      try {
        if (child.pid) process.kill(-child.pid, "SIGTERM");
      } catch (error) {
        if (error.code !== "ESRCH") throw error;
      }
      const killTimer = setTimeout(() => {
        try {
          if (child.pid) process.kill(-child.pid, "SIGKILL");
        } catch {}
      }, 2000);
      try {
        await exited;
      } finally {
        clearTimeout(killTimer);
      }
      rejectPending(
        failure("Chromium connection is closed", "EGO_BROWSER_UNAVAILABLE"),
      );
      await rm(profileDir, {
        recursive: true,
        force: true,
        maxRetries: 5,
        retryDelay: 100,
      });
      signal?.removeEventListener("abort", abort);
    })());
  }
  function abort() {
    void close();
  }
  signal?.addEventListener("abort", abort, { once: true });
  if (signal?.aborted) {
    await close();
    signal.throwIfAborted();
  }
  try {
    await call("Browser.getVersion", {}, undefined, 15000);
  } catch (error) {
    await close();
    throw error;
  }
  return { ego, close, profileDir, pid: child.pid };
}
