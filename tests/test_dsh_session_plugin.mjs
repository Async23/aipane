import assert from "node:assert/strict"
import { execFile } from "node:child_process"
import { mkdtemp, mkdir, writeFile, rm } from "node:fs/promises"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { promisify } from "node:util"
import test from "node:test"

test("selected Channel follows switches, ignores background roots, and survives plugin handoff", async () => {
  const home = await mkdtemp(join(tmpdir(), "aipane-dsh-session-"))
  try {
    const registry = join(home, ".dsh/profiles/dsh-tui/node_modules/@deepseek-harness-tui/dsh-tui/lib/types/adapter/channel")
    await mkdir(registry, { recursive: true })
    await writeFile(join(registry, "package.json"), '{"type":"module"}')
    await writeFile(join(registry, "host-registry.js"), `
      export const getRegisteredTuiChannel = ctx => ctx.channel;
      export const onTuiChannelRegistered = (ctx, listener) => () => {};
    `)
    const script = `
      import assert from 'node:assert/strict';
      import {readFileSync,existsSync} from 'node:fs';
      import {apply} from ${JSON.stringify(new URL("../integrations/dsh/aipane-session.mjs", import.meta.url).href)};
      const listeners=new Set(), disposers=[];
      const roots=['old','new','background'].map(id=>({session:{id,header:{cwd:process.env.HOME}}}));
      roots[1].session.header.parentSession='old';
      const child={session:{id:'child',header:{origin:'subagent',cwd:process.env.HOME}}};
      const agents=[...roots,child];
      const channel={agentId:'old',subscribe:fn=>{listeners.add(fn);return()=>listeners.delete(fn)}};
      const ctx={channel,agents:{get:id=>agents.find(a=>a.session.id===id),list:()=>agents},
        get:()=>undefined,effect:setup=>disposers.push(setup())};
      if (process.env.AIPANE_TEST_REGISTRY==='legacy') ctx.agents.roots=()=>roots;
      const path=process.env.DSH_HOME+'/aipane/sessions/'+process.pid+'.json';
      const record=()=>JSON.parse(readFileSync(path,'utf8'));
      const emit=()=>{for(const fn of listeners)fn()};
      await apply(ctx);
      assert.equal(record().session_id,'old');
      assert.equal(record().socket,'/tmp/socket,with,commas');
      emit(); assert.equal(record().session_id,'old');
      channel.agentId='child';emit();assert.equal(existsSync(path),false);
      channel.agentId='new';emit();assert.equal(record().session_id,'new');
      channel.agentId='old';emit();assert.equal(record().session_id,'old');
      const first=record().instance;
      await apply(ctx); const second=record().instance;
      assert.notEqual(first,second);
      emit();assert.equal(record().instance,second);
      await disposers[0]();assert.equal(record().instance,second);
      roots[0].session.header.cwd='';emit();assert.equal(existsSync(path),false);
      roots[0].session.header.cwd=process.env.HOME;emit();assert.equal(record().instance,second);
      await disposers[1]();assert.equal(existsSync(path),false);
    `
    // Missing aipane-bind exercises asynchronous spawn failure without taking
    // down the host or suppressing its authoritative selected-session record.
    for (const registryVersion of ["legacy", "current"]) {
      await promisify(execFile)(process.execPath, ["--input-type=module", "-e", script], {
        env: { ...process.env, HOME: home, DSH_HOME: join(home, ".dsh"),
          AIPANE_TEST_REGISTRY: registryVersion, TMUX: "/tmp/socket,with,commas,123,0", TMUX_PANE: "%9" },
        timeout: 10000,
      })
    }
  } finally { await rm(home, { recursive: true, force: true }) }
})

test("bundled dsh-tui (>=0.21.3) resolves registration chunk, shares WeakMap, and tracks late/unregistered channels", async () => {
  const home = await mkdtemp(join(tmpdir(), "aipane-dsh-session-bundle-"))
  try {
    const pkgDir = join(home, ".dsh/profiles/dsh-tui/node_modules/@deepseek-harness-tui/dsh-tui")
    const typesChannelDir = join(pkgDir, "lib/types/adapter/channel")
    const adapterDir = join(pkgDir, "lib/bundle/dsh-adapter")
    const chunksDir = join(pkgDir, "lib/bundle/chunks")
    await mkdir(typesChannelDir, { recursive: true })
    await mkdir(adapterDir, { recursive: true })
    await mkdir(chunksDir, { recursive: true })
    await writeFile(join(pkgDir, "package.json"), '{"type":"module"}')
    // Bundled releases keep only .d.ts under lib/types/adapter/channel/.
    await writeFile(join(typesChannelDir, "host-registry.d.ts"), "export {};\n")
    await writeFile(join(chunksDir, "chunk-TESTHASH.js"), `
      const registrations = new WeakMap();
      const listeners = new WeakMap();
      export function registerTuiChannel(ctx, channel) {
        const reg = Object.freeze({ channel, token: Symbol("reg") });
        registrations.set(ctx, reg);
        for (const fn of [...(listeners.get(ctx) ?? [])]) fn(reg);
        return () => {
          if (registrations.get(ctx)?.token !== reg.token) return false;
          registrations.delete(ctx);
          for (const fn of [...(listeners.get(ctx) ?? [])]) fn(undefined);
          return true;
        };
      }
      export function getTuiChannelRegistration(ctx) {
        return registrations.get(ctx);
      }
      export function onTuiChannelRegistration(ctx, listener) {
        let set = listeners.get(ctx);
        if (!set) { set = new Set(); listeners.set(ctx, set); }
        set.add(listener);
        return () => { set.delete(listener); };
      }
    `)
    await writeFile(join(adapterDir, "plugin.js"), `
      import {
        getTuiChannelRegistration,
        onTuiChannelRegistration,
        registerTuiChannel
      } from "../chunks/chunk-TESTHASH.js";
      export { registerTuiChannel };
    `)

    const script = `
      import assert from 'node:assert/strict';
      import { existsSync, readFileSync } from 'node:fs';
      import { pathToFileURL } from 'node:url';
      import { apply } from ${JSON.stringify(new URL("../integrations/dsh/aipane-session.mjs", import.meta.url).href)};
      const { registerTuiChannel } = await import(pathToFileURL(${JSON.stringify(join(adapterDir, "plugin.js"))}).href);
      const listeners = new Set(), disposers = [];
      const roots = ['alpha', 'beta'].map(id => ({ session: { id, header: { cwd: process.env.HOME } } }));
      const sub = { session: { id: 'sub', header: { origin: 'subagent', cwd: process.env.HOME } } };
      const agents = [...roots, sub];
      const channel = { agentId: 'alpha', subscribe: fn => { listeners.add(fn); return () => listeners.delete(fn); } };
      const ctx = {
        agents: { get: id => agents.find(a => a.session.id === id), list: () => agents },
        get: () => undefined,
        effect: setup => disposers.push(setup()),
      };
      const path = process.env.DSH_HOME + '/aipane/sessions/' + process.pid + '.json';
      const record = () => JSON.parse(readFileSync(path, 'utf8'));
      const emit = () => { for (const fn of listeners) fn(); };

      // Late registration: apply before the TUI registers its channel.
      await apply(ctx);
      assert.equal(existsSync(path), false);

      const unregister = registerTuiChannel(ctx, channel);
      assert.equal(record().session_id, 'alpha');

      channel.agentId = 'sub'; emit();
      assert.equal(existsSync(path), false);

      channel.agentId = 'beta'; emit();
      assert.equal(record().session_id, 'beta');

      // Hot-reload handoff while channel is already registered.
      const first = record().instance;
      await apply(ctx);
      const second = record().instance;
      assert.notEqual(first, second);
      await disposers[0]();
      assert.equal(record().instance, second);

      // Channel disposal clears the active session record.
      unregister();
      assert.equal(existsSync(path), false);

      await disposers[1]();
    `
    await promisify(execFile)(process.execPath, ["--input-type=module", "-e", script], {
      env: { ...process.env, HOME: home, DSH_HOME: join(home, ".dsh"),
        TMUX: "/tmp/socket,with,commas,123,0", TMUX_PANE: "%12" },
      timeout: 10000,
    })
  } finally { await rm(home, { recursive: true, force: true }) }
})

test("missing registry fails closed without guessing a root session", async () => {
  const home = await mkdtemp(join(tmpdir(), "aipane-dsh-session-missing-"))
  try {
    const script = `
      import assert from 'node:assert/strict';
      import { existsSync } from 'node:fs';
      import { apply } from ${JSON.stringify(new URL("../integrations/dsh/aipane-session.mjs", import.meta.url).href)};
      const warnings = [];
      const root = { session: { id: 'only-root', header: { cwd: process.env.HOME } } };
      const ctx = {
        agents: { get: id => id === 'only-root' ? root : undefined, list: () => [root] },
        get: () => undefined,
        effect: () => {},
        logger: { warn: msg => warnings.push(msg) },
      };
      await apply(ctx);
      assert.equal(warnings.length, 1);
      assert.equal(existsSync(process.env.DSH_HOME + '/aipane/sessions/' + process.pid + '.json'), false);
    `
    await promisify(execFile)(process.execPath, ["--input-type=module", "-e", script], {
      env: { ...process.env, HOME: home, DSH_HOME: join(home, ".dsh"),
        TMUX: "/tmp/socket,123,0", TMUX_PANE: "%13" },
      timeout: 10000,
    })
  } finally { await rm(home, { recursive: true, force: true }) }
})
