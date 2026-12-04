<template>
  <q-page class="q-pa-md">
    <div class="text-h6 q-mb-md">Рассылки</div>
    <q-banner class="bg-blue-1 q-mb-md" rounded>
      Сообщение получат только клиенты с действующим согласием на рекламу (38‑ФЗ). Это реклама: начните текст с «Реклама.» Не смешивайте с сервисными уведомлениями о баллах.
    </q-banner>
    <q-input v-model="body" type="textarea" outlined autogrow label="Текст сообщения" class="q-mb-md" />
    <q-btn color="primary" text-color="dark" :loading="busy" label="Отправить" @click="send" />
    <div v-if="msg" class="text-positive q-mt-sm">{{ msg }}</div>
    <div v-if="error" class="text-negative q-mt-sm">{{ error }}</div>
    <q-list bordered separator class="q-mt-lg">
      <q-item v-for="b in items" :key="b.id">
        <q-item-section>
          <q-item-label>{{ b.body }}</q-item-label>
          <q-item-label caption>
            Аудитория: {{ b.audience_count }} · Доставлено: {{ b.sent_count }}
            <template v-if="failedOf(b) != null"> · Ошибки: {{ failedOf(b) }}</template>
            <template v-if="statusOf(b)"> · {{ statusLabel(statusOf(b)) }}</template>
          </q-item-label>
        </q-item-section>
      </q-item>
    </q-list>
  </q-page>
</template>
<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from "vue";
import { api } from "@/shared/api";

type BroadcastRow = {
  id: string;
  body: string;
  audience_count: number;
  sent_count: number;
  meta?: { status?: string; failed?: number; pending?: number };
};

const body = ref("");
const busy = ref(false);
const msg = ref("");
const error = ref("");
const items = ref<BroadcastRow[]>([]);
let pollTimer: ReturnType<typeof setInterval> | null = null;

function statusOf(b: BroadcastRow): string {
  return String(b.meta?.status || "");
}

function failedOf(b: BroadcastRow): number | null {
  const n = b.meta?.failed;
  return typeof n === "number" ? n : null;
}

function statusLabel(status: string): string {
  switch (status) {
    case "queued":
    case "queued_retry":
      return "в очереди";
    case "running":
      return "отправляется…";
    case "done":
      return "готово";
    default:
      return status;
  }
}

function isInFlight(b: BroadcastRow): boolean {
  const s = statusOf(b);
  if (s === "running" || s === "queued" || s === "queued_retry") return true;
  if (!s && b.sent_count < b.audience_count) return true;
  return false;
}

function stopPoll() {
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
}

function startPoll() {
  stopPoll();
  pollTimer = setInterval(() => {
    void load().then(() => {
      if (!items.value.some(isInFlight)) stopPoll();
    });
  }, 2500);
}

async function load() {
  const data = await api<{ results: BroadcastRow[] }>("/api/v1/broadcasts");
  items.value = data.results || [];
}

async function send() {
  busy.value = true;
  msg.value = "";
  error.value = "";
  try {
    const r = await api<{ audience_count: number; id?: string }>("/api/v1/broadcasts", {
      method: "POST",
      json: { body: body.value },
    });
    msg.value = `Отправка… Получат ${r.audience_count} клиентов с согласием на рекламу.`;
    body.value = "";
    await load();
    startPoll();
  } catch (e: unknown) {
    error.value = (e as { message?: string }).message || "Ошибка";
  } finally {
    busy.value = false;
  }
}

onMounted(async () => {
  await load();
  if (items.value.some(isInFlight)) startPoll();
});

onBeforeUnmount(stopPoll);
</script>
