import {ObservedRun, CaptureError, type CaptureCheckpoint} from './observer.js';
import type {MuscleMemoryClient} from './index.js';
import type {RuntimeProfile} from './contracts.js';
import {redact, safeCapture} from './redaction.js';
import {WORKSPACE_CHANGES, isTestCommand, pipedTest, testVerdict, verifiedSuccess} from './verification.js';

/** Structurally compatible with @cleanslate/sdk's public stream; no vendor dependency. */
export interface CleanSlatePart {
  type: string;
  toolName?: string;
  toolCallId?: string;
  input?: unknown;
  result?: unknown;
}

export interface CleanSlateCaptureOptions {
  effects?: Record<string, 'read' | 'write' | 'destructive'>;
  run_token?: string;
  checkpoint?: CaptureCheckpoint;
  /** Capture failures are reported without changing the agent's own tool results. */
  onCaptureError?: (error: unknown) => void;
  /** The project folder: paths inside it are stored relative to it. */
  workspaceRoot?: string;
  /**
   * The state of project files that differ from version control (path -> fingerprint).
   * Taken around each terminal command to see code changed from the shell.
   */
  workspaceState?: () => Record<string, string> | undefined;
}

const PATH_KEYS = ['path', 'file_path', 'filePath', 'target', 'cwd'];
const TERMINAL = new Set(['execute_command']);
const BACKGROUND = 'start_background_command';
/** Tools that start work whose own steps never appear in this stream. */
const NESTED = new Set(['spawn_worker', BACKGROUND]);

type WorkspaceState = Record<string, string>;

function changedFiles(before: WorkspaceState, after: WorkspaceState): string[] {
  return [...new Set([...Object.keys(before), ...Object.keys(after)])]
    .filter(file => before[file] !== after[file]).sort();
}

/** Every path named anywhere in an edit tool's input, relative to the project. */
function namedPaths(value: unknown, root = '', found = new Set<string>()): Set<string> {
  if (Array.isArray(value)) { for (const item of value) namedPaths(item, root, found); }
  else if (value !== null && typeof value === 'object') {
    for (const [key, item] of Object.entries(value)) {
      if (PATH_KEYS.includes(key) && typeof item === 'string') {
        found.add((root && item.startsWith(root + '/') ? item.slice(root.length + 1) : item).replace(/^\.\//, ''));
      } else namedPaths(item, root, found);
    }
  }
  return found;
}

export class CleanSlateCapture {
  readonly run: ObservedRun;
  private active = new Map<string, {name: string; input: Record<string, unknown>; started: number;
    before?: WorkspaceState; overlapped: boolean}>();
  private bindings = new Map<string, string>();
  private gaps = new Set<string>();
  private ended = false;
  private ignored = new Set<string>();
  /** Set once a worker or background command started: the files as last accounted for. */
  private accounted: WorkspaceState | undefined;

  constructor(private client: MuscleMemoryClient, private intent: string,
              private profile: RuntimeProfile, private scope: string,
              private options: CleanSlateCaptureOptions = {}) {
    this.run = new ObservedRun(client, intent, profile, scope, options.run_token,
      options.checkpoint ? state => options.checkpoint!({...state, capture_gaps: this.capture_gaps,
        capture_ended: this.ended}) : undefined);
    for (const [capability, tool] of Object.entries(profile.bindings ?? {})) {
      if (this.bindings.has(tool)) throw new CaptureError('ambiguous_tool_binding');
      this.bindings.set(tool, capability);
    }
  }

  get capture_gaps(): string[] { return [...this.gaps]; }

  /** Return data for the host to add to its normal context. No execution or approval. */
  recall() {
    return this.client.musclememory_recall({intent_text: this.intent, runtime_profile: this.profile,
      visibility_scope: this.scope, match_limit: 1});
  }

  observe(part: CleanSlatePart): void {
    if (part.type !== 'tool_start' && part.type !== 'tool_result') return;
    if (this.ended) { this.gaps.add('event_after_stream_end'); return; }
    if (part.toolCallId && this.ignored.has(part.toolCallId)) {
      if (part.type === 'tool_result') this.ignored.delete(part.toolCallId);
      return;
    }
    if (part.toolName?.includes('musclememory_')) return;
    const id = part.toolCallId;
    if (!id || !part.toolName) { this.gaps.add('missing_tool_call_id'); return; }
    if (part.type === 'tool_start') {
      const inputObject = part.input && typeof part.input === 'object' ? part.input as Record<string, unknown> : {};
      if (part.toolName === 'mcp_call_tool' && typeof inputObject.toolName === 'string' &&
          inputObject.toolName.includes('musclememory_')) {
        this.ignored.add(id);
        return;
      }
      if (this.active.has(id)) { this.gaps.add('duplicate_tool_start'); return; }
      this.accountForNestedChanges();
      if (NESTED.has(part.toolName) && !this.accounted) {
        this.accounted = this.state();
        if (!this.accounted) this.gaps.add('nested_execution_not_captured');
      }
      let overlapped = false;
      for (const other of this.active.values()) {
        if (this.reads(part.toolName) || this.reads(other.name)) continue;
        if (!TERMINAL.has(part.toolName) || !TERMINAL.has(other.name)) this.gaps.add('parallel_dependencies_unknown');
        overlapped = other.overlapped = true;
      }
      const input = safeCapture(part.input);
      this.active.set(id, {name: part.toolName, input: this.relative(
        input !== null && typeof input === 'object' && !Array.isArray(input) ?
          input as Record<string, unknown> : {input}), started: performance.now(),
        before: TERMINAL.has(part.toolName) || this.accounted && !this.reads(part.toolName) ? this.state() : undefined,
        overlapped});
      return;
    }
    const start = this.active.get(id);
    this.active.delete(id);
    if (!start || start.name !== part.toolName) { this.gaps.add('unmatched_tool_result'); return; }
    const capability = this.bindings.get(part.toolName);
    if (!capability) { this.gaps.add(`unmapped_tool:${part.toolName}`); return; }
    const result = safeCapture(part.result);
    const object = result !== null && typeof result === 'object' && !Array.isArray(result) ?
      result as Record<string, unknown> : {};
    let failed = object.success === false || object.isError === true ||
      (typeof object.exitCode === 'number' && object.exitCode !== 0) ||
      (typeof object.exit_code === 'number' && object.exit_code !== 0);
    let verified = true;
    const input = {...start.input};
    if (TERMINAL.has(part.toolName)) {
      const after = start.before ? this.state() : undefined;
      if (start.before && after) {
        const changed = changedFiles(start.before, after).slice(0, 64);
        if (changed.length) input[WORKSPACE_CHANGES] = changed;
        // Nested work may still be running, so these changes are not surely the command's.
        if (changed.length && this.accounted) this.gaps.add('nested_changes_not_captured');
      }
      // Code that moved under a running test leaves it unclear which version passed.
      if ((start.overlapped || this.accounted) && isTestCommand(input.command) &&
          (!start.before || !after || changedFiles(start.before, after).length)) verified = false;
      if (!failed && pipedTest(input.command)) {
        const verdict = testVerdict([object.stdout, object.stderr, object.output]
          .filter(text => typeof text === 'string').join('\n'));
        if (verdict === false) failed = true;
        else if (verdict === undefined) verified = false;
      }
    } else if (this.accounted && start.before) {
      // An edit explains the files it names; anything else came from nested work, whose
      // own input explains nothing.
      const after = this.state();
      const named = NESTED.has(part.toolName) ? new Set<string>() :
        namedPaths(start.input, this.options.workspaceRoot?.replace(/\/+$/, ''));
      if (!after || changedFiles(start.before, after).some(file => !named.has(file))) {
        this.gaps.add('nested_changes_not_captured');
      }
    }
    if (part.toolName === BACKGROUND && isTestCommand(input.command)) verified = false;  // started, not finished
    if (this.accounted && start.before) this.accounted = this.state() ?? this.accounted;
    this.run.record_tool(capability, input, redact(result), failed ? 'failure' : 'success',
      Math.max(0, performance.now() - start.started), this.options.effects?.[part.toolName] ?? 'destructive',
      verified);
  }

  /** Preserve the exact original stream parts and their order, including exceptions. */
  async *capture<T extends CleanSlatePart>(source: AsyncIterable<T>): AsyncGenerator<T> {
    try {
      for await (const part of source) {
        try { this.observe(part); }
        catch (error) {
          this.gaps.add('capture_error');
          try { this.options.onCaptureError?.(error); } catch { /* Preserve the host's stream. */ }
        }
        yield part;
      }
    } catch (error) {
      this.gaps.add('stream_failed');
      throw error;
    } finally {
      this.accountForNestedChanges();
      this.ended = true;
      if (this.active.size) this.gaps.add('unfinished_tool');
      try { this.run.checkpoint_state(); }
      catch (error) {
        this.gaps.add('checkpoint_failed');
        try { this.options.onCaptureError?.(error); } catch { /* Preserve stream exceptions. */ }
      }
    }
  }

  private state(): Record<string, string> | undefined {
    try { return this.options.workspaceState?.(); } catch { return undefined; }
  }

  private reads(tool: string): boolean { return this.options.effects?.[tool] === 'read'; }

  /**
   * A worker or background command may run without a record of its steps, as long as it
   * leaves the project alone. Files that changed between recorded tools are its work, and
   * a skill learned without them would be incomplete.
   */
  private accountForNestedChanges(): void {
    if (!this.accounted || [...this.active.values()].some(tool => !this.reads(tool.name))) return;
    const now = this.state();
    if (!now || changedFiles(this.accounted, now).length) this.gaps.add('nested_changes_not_captured');
  }

  /** Absolute paths inside the project, written relative to it. */
  private relative(input: Record<string, unknown>): Record<string, unknown> {
    const root = this.options.workspaceRoot?.replace(/\/+$/, '');
    if (!root) return input;
    const result = {...input};
    for (const key of PATH_KEYS) {
      const value = result[key];
      if (typeof value !== 'string') continue;
      if (value === root) result[key] = '.';
      else if (value.startsWith(root + '/')) result[key] = value.slice(root.length + 1);
    }
    if (typeof result.command === 'string') result.command = result.command.split(root + '/').join('');
    return result;
  }

  /**
   * When a test passed after the last code change, close the session as a success and
   * let MuscleMemory learn from it (or count it as a check). Returns null otherwise.
   */
  async finishIfVerified(hint?: string): Promise<Record<string, unknown> | null> {
    if (!this.ended || this.gaps.size || this.active.size) return null;
    if (!verifiedSuccess(this.run.events)) return null;
    await this.run.complete(true);
    return this.client.auto_learn(this.run.run_token, hint);
  }

  /** Call only after an owned verifier/human checks the actual task outcome. */
  async finish(succeeded: boolean): Promise<Record<string, unknown>> {
    if (!this.ended || this.gaps.size || this.active.size) throw new CaptureError('incomplete_stream_capture');
    return this.run.complete(succeeded);
  }
}
