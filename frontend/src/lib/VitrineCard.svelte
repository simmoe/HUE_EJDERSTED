<script lang="ts">
  import { onMount } from 'svelte';
  import Card from '$lib/Card.svelte';
  import VolumeKnob from '$lib/VolumeKnob.svelte';

  type Mode = 'levende' | 'glød' | 'puls' | 'flimmer' | 'sluk';
  const MODES: { cmd: Mode; label: string }[] = [
    { cmd: 'levende', label: 'levende' },
    { cmd: 'glød', label: 'glød' },
    { cmd: 'puls', label: 'puls' },
    { cmd: 'flimmer', label: 'flimmer' },
    { cmd: 'sluk', label: 'sluk' },
  ];

  let online = $state(false);
  let mode = $state<Mode | null>(null);
  let level = $state(50);
  let lastOn = $state<Mode>('levende');
  let busy = $state(false);
  let levelTimer: ReturnType<typeof setTimeout> | undefined;
  let draggingUntil = 0;

  function apply(data: { online?: boolean; mode?: Mode | null; level?: number | null }) {
    if (typeof data.online === 'boolean') online = data.online;
    if (data.mode) {
      mode = data.mode;
      if (data.mode !== 'sluk') lastOn = data.mode;
    }
    // Don't let a poll snap the knob back while the finger is on it.
    if (typeof data.level === 'number' && Date.now() > draggingUntil) level = data.level;
  }

  async function load() {
    try {
      const r = await fetch('/api/vitrine');
      if (r.ok) apply(await r.json());
    } catch {
      /* hub unreachable: keep the last view */
    }
  }

  async function send(body: Record<string, unknown>) {
    try {
      const r = await fetch('/api/vitrine', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      if (r.ok) apply(await r.json());
    } catch {
      /* status poll shows the truth */
    }
  }

  async function setMode(next: Mode) {
    if (busy) return;
    busy = true;
    mode = next;
    if (next !== 'sluk') lastOn = next;
    await send({ cmd: next });
    busy = false;
  }

  function setLevel(v: number) {
    level = Math.round(v);
    draggingUntil = Date.now() + 1500;
    clearTimeout(levelTimer);
    levelTimer = setTimeout(() => {
      void send({ cmd: 'styrke', value: level });
      if (mode === 'sluk') void setMode(lastOn);
    }, 250);
  }

  onMount(() => {
    void load();
    const id = setInterval(load, 5000);
    return () => {
      clearInterval(id);
      clearTimeout(levelTimer);
    };
  });

  const off = $derived(mode === 'sluk');
</script>

<Card name="Vitrine" status={online ? '' : 'offline'} online={online && !off}>
  <div class="vitrine">
    <div class="knob-wrap">
      <VolumeKnob
        value={off ? 0 : level}
        muted={off}
        onchange={setLevel}
        onmute={() => setMode(off ? lastOn : 'sluk')}
      />
    </div>
    <div class="modes" role="group" aria-label="Vitrine-mønster">
      {#each MODES as m (m.cmd)}
        <button
          type="button"
          class="action-btn"
          class:active={mode === m.cmd}
          disabled={busy}
          onclick={() => setMode(m.cmd)}>{m.label}</button
        >
      {/each}
    </div>
  </div>
</Card>

<style>
  .vitrine {
    height: 100%;
    min-height: 0;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: space-evenly;
    gap: 14px;
  }

  .knob-wrap {
    width: 100%;
    max-width: 200px;
    margin: 0 auto;
  }

  .modes {
    display: flex;
    flex-wrap: wrap;
    justify-content: center;
    gap: 6px;
  }
</style>
