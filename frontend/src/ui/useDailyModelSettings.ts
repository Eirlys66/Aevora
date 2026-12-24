import { useState, type ComponentProps } from "react";
import * as api from "../api";
import type { DailyModelPreset, DailyModelProfile } from "../api";
import type DailyModelSettings from "../components/DailyModelSettings";
import type { ModelDraft, ModelNotice } from "../components/DailyModelSettings";

/** Model configuration state stays mounted with the chat, independently of sends. */
export function useDailyModelSettings(onError: (message: string | null) => void, onOpen: () => void) {
  const [profiles, setProfiles] = useState<DailyModelProfile[]>([]);
  const [presets, setPresets] = useState<DailyModelPreset[]>([]);
  const [profileDrafts, setProfileDrafts] = useState<Record<string, ModelDraft>>({});
  const [availableModels, setAvailableModels] = useState<Record<string, string[]>>({});
  const [fetchingModels, setFetchingModels] = useState("");
  const [modelNotices, setModelNotices] = useState<Record<string, ModelNotice>>({});
  const [savingProfile, setSavingProfile] = useState("");

  async function openModels() {
    try {
      const response = await api.listModelProfiles();
      setProfiles(response.profiles);
      setPresets(response.presets ?? []);
      setAvailableModels({});
      setModelNotices({});
      setProfileDrafts(Object.fromEntries(response.profiles.map((profile) => [profile.role, {
        temperature: profile.temperature ?? "",
        reasoning_effort: profile.reasoning_effort ?? "default", background_reasoning_effort:profile.background_reasoning_effort??"default",
        provider: profile.provider, account_id: profile.account_id ?? "", model_context_tokens: profile.model_context_tokens ?? "",
        base_url: profile.base_url, model: profile.model, api_key: "", preset_id: "", clear_credential: false,
        max_input_tokens: profile.max_input_tokens ?? "",
        hard_input_tokens: profile.hard_input_tokens ?? "",
        protocol: profile.protocol === "api" ? "api" : "chat",
        threshold: profile.threshold ?? "",
      }])));
      onOpen();
    } catch (error) { onError(error instanceof Error ? error.message : "读取模型配置失败"); }
  }

  /** 组装模型配置请求体；输入容量留空表示回到服务端缺省值。 */
  function profilePayload(values: ModelDraft, role: string) {
    const parseCapacity = (raw: string | number, title: string) => {
      if (String(raw).trim() === "") return null;
      const value = Number(raw);
      if (!Number.isSafeInteger(value) || value <= 0) throw new Error(`${title}必须为正整数 tokens`);
      return value;
    };
    return {
      ...(values.provider !== "chatgpt_subscription" && !["embedding", "reranker"].includes(role) ? {
        temperature: String(values.temperature ?? "").trim() === "" ? null : (() => {
          const number = Number(values.temperature);
          if (!Number.isFinite(number) || number < 0 || number > 2) throw new Error("温度必须在 0 到 2 之间，或留空跟随平台");
          return number;
        })(),
      } : {}),
      reasoning_effort: values.reasoning_effort ?? "default", background_reasoning_effort:values.background_reasoning_effort??"default",
      provider: values.provider || "openai_compatible", base_url: values.provider === "chatgpt_subscription" ? "https://api.openai.com/v1" : values.base_url, model: values.model,
      ...(values.provider === "chatgpt_subscription" ? { account_id: values.account_id, model_context_tokens: parseCapacity(values.model_context_tokens, "模型上下文窗口") } : {}),
      api_key: values.api_key, ...(values.preset_id && !values.api_key && !values.clear_credential ? { preset_id: values.preset_id } : {}), clear_credential: values.clear_credential,
      max_input_tokens: parseCapacity(values.max_input_tokens, "工作窗口"),
      hard_input_tokens: parseCapacity(values.hard_input_tokens, "输入硬墙"),
      // 只有重排模型有这两项：协议决定走哪条打分路，阈值随协议各自校准。
      ...(role === "reranker" ? {
        protocol: values.protocol,
        threshold: String(values.threshold).trim() === "" ? null : (() => {
          const number = Number(values.threshold);
          if (!Number.isFinite(number) || number < 0 || number > 1) throw new Error("精排阈值必须在 0 到 1 之间");
          return number;
        })(),
      } : {}),
    };
  }

  async function saveProfile(role: string) {
    const values = profileDrafts[role];
    if (!values) return;
    setSavingProfile(role);
    setModelNotices((old) => { const next = { ...old }; delete next[role]; return next; });
    try {
      const updated = await api.saveModelProfile(role, profilePayload(values, role));
      setProfiles((items) => items.map((item) => item.role === role ? updated : item));
      setProfileDrafts((old) => ({ ...old, [role]: { ...old[role], api_key: "", preset_id: "", clear_credential: false } }));
      api.listModelProfiles().then((res) => setPresets(res.presets ?? [])).catch(() => {});
      setModelNotices((old) => ({ ...old, [role]: { kind: "success", message: `模型配置已保存。${updated.provider === "chatgpt_subscription" && updated.window_notice ? updated.window_notice : ""}` } }));
    } catch (error) {
      const message = error instanceof Error ? error.message : "保存模型配置失败";
      setModelNotices((old) => ({ ...old, [role]: { kind: "error", message } }));
      onError(message);
    } finally { setSavingProfile(""); }
  }

  async function fetchModels(role: string) {
    const values = profileDrafts[role];
    if (!values) return;
    setFetchingModels(role);
    setModelNotices((old) => { const next = { ...old }; delete next[role]; return next; });
    try {
      if (values.provider === "chatgpt_subscription") {
        if (!values.account_id) throw new Error("请先连接并选择 ChatGPT 账号。");
        const models = await api.listChatGPTModels(values.account_id);
        setAvailableModels((old) => ({ ...old, [role]: models.map(item => item.id) }));
        setModelNotices((old) => ({ ...old, [role]: models.length ? { kind: "success", message: `已读取 ${models.length} 个订阅模型，请选择后保存。` } : { kind: "error", message: "此账号未返回可用的订阅模型。" } }));
        return;
      }
      // 先将连接配置安全保存到服务端；随后由服务端持密钥请求模型列表。
      const updated = await api.saveModelProfile(role, profilePayload(values, role));
      setProfiles((items) => items.map((item) => item.role === role ? updated : item));
      setProfileDrafts((old) => ({ ...old, [role]: { ...old[role], api_key: "", preset_id: "", clear_credential: false } }));
      api.listModelProfiles().then((res) => setPresets(res.presets ?? [])).catch(() => {});
      const models = await api.listAvailableModels(role);
      setAvailableModels((old) => ({ ...old, [role]: models }));
      setModelNotices((old) => ({ ...old, [role]: models.length === 0
        ? { kind: "error", message: "服务端没有返回可选择的模型。" }
        : { kind: "success", message: `已读取 ${models.length} 个模型，请选择后保存模型配置。` } }));
    } catch (error) {
      setModelNotices((old) => ({ ...old, [role]: { kind: "error", message: error instanceof Error ? error.message : "拉取模型列表失败" } }));
    } finally { setFetchingModels(""); }
  }

  async function deletePreset(presetId: string) {
    try {
      const res = await api.deleteModelPreset(presetId);
      setPresets(res.presets ?? []);
      setProfileDrafts((old) => Object.fromEntries(
        Object.entries(old).map(([r, d]) => [r, d.preset_id === presetId ? { ...d, preset_id: "" } : d])
      ));
    } catch (error) {
      onError(error instanceof Error ? error.message : "移除已保存连接失败");
    }
  }

  const modelSettings: Omit<ComponentProps<typeof DailyModelSettings>, "onClose"> = {
    profiles, presets, drafts: profileDrafts, availableModels, notices: modelNotices,
    fetchingRole: fetchingModels, savingRole: savingProfile,
    onDeletePreset: (presetId) => void deletePreset(presetId),
    onChange: (role, patch) => {
      setProfileDrafts((old) => ({ ...old, [role]: { ...old[role], ...patch } }));
      if (patch.provider !== undefined || patch.account_id !== undefined) setAvailableModels((old) => ({ ...old, [role]: [] }));
      setModelNotices((old) => { const next = { ...old }; delete next[role]; return next; });
    },
    onFetch: (role) => void fetchModels(role),
    onSave: (role) => void saveProfile(role),
  };
  return { openModels, modelSettings };
}
