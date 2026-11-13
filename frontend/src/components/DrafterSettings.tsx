/**
 * 工作区「模型」配置面板（讨论回话 + 提案起草共用同一个模型）。
 *
 * 与日常区的「模型配置」是**两套独立存储**：这里只影响工作区的讨论回复与起草，
 * 改它不会动到日常聊天用的 `data/model_profiles.json`。
 *
 * 三条行为约定：
 *
 * 1. 密钥只写服务器私有文件（0600）；读回来永远只有「已配置 / 未配置」，
 *    输入框留空表示**保持不变**，不是清空。
 * 2. 「保存并拉取模型」分两步是有意的：先把地址与密钥存到服务端，
 *    再由服务端持密钥去要模型列表——密钥不必出现在浏览器发出的列表请求里。
 * 3. 「测试工具调用」用**已保存**的配置发一次真实请求，所以按钮会先保存。
 *    它只看模型会不会返回 `tool_calls`，**不执行任何工具**；而起草流程
 *    本身并没有给模型任何工具，这个结果只说明"将来能不能用"。
 */

import { useCallback, useEffect, useState } from "react";
import * as api from "../api";
import type { DrafterConfig, DrafterProbeResult } from "../api";
import { errorMessage } from "../format";

interface Props {
  onClose: () => void;
}

type Busy = "idle" | "save" | "models" | "probe" | "clear";

export default function DrafterSettings({ onClose }: Props) {
  const [config, setConfig] = useState<DrafterConfig | null>(null);
  const [baseUrl, setBaseUrl] = useState("");
  const [model, setModel] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [clearKey, setClearKey] = useState(false);
  const [timeoutSeconds, setTimeoutSeconds] = useState(60);
  const [models, setModels] = useState<string[]>([]);
  const [busy, setBusy] = useState<Busy>("idle");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [probe, setProbe] = useState<DrafterProbeResult | null>(null);

  const apply = useCallback((next: DrafterConfig) => {
    setConfig(next);
    setBaseUrl(next.saved.base_url);
    setModel(next.saved.model);
    setTimeoutSeconds(next.saved.timeout_seconds || 60);
    setApiKey("");
    setClearKey(false);
  }, []);

  useEffect(() => {
    let alive = true;
    api
      .getDrafterConfig()
      .then((next) => {
        if (!alive) return;
        apply(next);
        setLoading(false);
      })
      .catch((err) => {
        if (!alive) return;
        setError(errorMessage(err));
        setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [apply]);

  const payload = () => ({
    base_url: baseUrl.trim(),
    model: model.trim(),
    api_key: apiKey.trim(),
    // 输入框被清空时 Number("") 是 0，JSON 里会变成 null 换来一个语焉不详的 422。
    // 这里夹到合法区间，让"手滑"表现为"按默认值保存"而不是一条红字。
    timeout_seconds: Number.isFinite(timeoutSeconds)
      ? Math.min(180, Math.max(5, Math.trunc(timeoutSeconds)))
      : 60,
    clear_credential: clearKey,
  });

  async function save(quiet = false): Promise<DrafterConfig | null> {
    setBusy("save");
    setError(null);
    setNotice(null);
    try {
      const next = await api.saveDrafterConfig(payload());
      apply(next);
      if (!quiet) setNotice("配置已保存。下次起草即按这份配置调用。");
      return next;
    } catch (err) {
      setError(errorMessage(err));
      return null;
    } finally {
      setBusy("idle");
    }
  }

  async function fetchModels() {
    setBusy("models");
    setError(null);
    setNotice(null);
    try {
      // 先保存：模型名称此刻可能还是空的，但服务端需要地址与密钥才能替你拉列表。
      const next = await api.saveDrafterConfig(payload());
      apply(next);
      const list = await api.listDrafterModels();
      setModels(list);
      setNotice(
        list.length
          ? `拉到 ${list.length} 个模型，从下拉里选择后再点「保存配置」。`
          : "服务端没有返回可选模型；可以直接手填模型名称。",
      );
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy("idle");
    }
  }

  async function runProbe() {
    setBusy("probe");
    setError(null);
    setNotice(null);
    setProbe(null);
    try {
      // 探测用的是服务端已保存的配置，所以先落盘，避免"测的是旧配置"。
      const next = await api.saveDrafterConfig(payload());
      apply(next);
      setProbe(await api.probeDrafterTools());
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy("idle");
    }
  }

  async function clearAll() {
    setBusy("clear");
    setError(null);
    setNotice(null);
    try {
      const next = await api.clearDrafterConfig();
      apply(next);
      setProbe(null);
      setModels([]);
      setNotice("已删除界面配置。若环境变量配了 AEVORA_DRAFTER_*，会回落到环境变量。");
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy("idle");
    }
  }

  const effective = config?.effective;
  const sourceLabel =
    effective?.source === "file"
      ? "界面配置"
      : effective?.source === "env"
        ? "环境变量"
        : "尚未配置";
  const keyConfigured = Boolean(
    config?.saved.credential_configured || config?.env.credential_configured,
  );
  const savedButInactive = Boolean(config?.saved.base_url && !config?.saved.model);
  const disabled = busy !== "idle";

  return (
    <div className="modal-backdrop" role="dialog" aria-modal="true" aria-labelledby="drafter-title">
      <div className="modal wide">
        <h2 id="drafter-title">工作区模型配置</h2>
        <p className="muted small">
          这里的模型负责两件事：讨论区回话、以及「让模型起草」。
          两者用的是同一个模型——聊得清楚才起草得准，换模型也就一起换。
          密钥写入服务器私有文件（0600），读取时不返回明文；与日常区的模型配置互相独立。
        </p>

        {loading ? (
          <p className="muted small">正在读取配置…</p>
        ) : (
          <>
            <div className={`model-source ${effective?.source === "none" ? "warn" : "ok"}`}>
              <strong>当前生效：{sourceLabel}</strong>
              {effective && effective.source !== "none" && (
                <span className="muted small">
                  {effective.model} · {effective.base_url}
                  {effective.key_source === "env" && " · 密钥来自环境变量"}
                </span>
              )}
              {effective?.source === "none" && (
                <span className="muted small">
                  讨论回复与起草都会返回 503。填好下面的地址与模型并保存即可。
                </span>
              )}
              {savedButInactive && (
                <span className="warn-line small">
                  接口地址已保存，但还没选模型，因此**尚未生效**——选好模型后再点一次「保存配置」。
                </span>
              )}
            </div>

            <form
              className="stack model-form"
              onSubmit={(event) => {
                event.preventDefault();
                void save();
              }}
            >
              <label className="field">
                <span>接口地址</span>
                <input
                  value={baseUrl}
                  onChange={(event) => setBaseUrl(event.target.value)}
                  placeholder="https://api.deepseek.com/v1"
                  spellCheck={false}
                  autoComplete="off"
                />
                <span className="hint">非本机服务必须使用 HTTPS；本机可用 http://127.0.0.1:端口。</span>
              </label>

              <label className="field">
                <span>模型名称</span>
                <div className="field-row">
                  <input
                    value={model}
                    onChange={(event) => setModel(event.target.value)}
                    placeholder="从列表里选，或手填模型名"
                    list="drafter-models"
                    spellCheck={false}
                    autoComplete="off"
                  />
                  <button
                    type="button"
                    className="btn tiny"
                    onClick={() => void fetchModels()}
                    disabled={disabled || !baseUrl.trim()}
                  >
                    {busy === "models" ? "读取中…" : "保存并拉取模型"}
                  </button>
                </div>
                <datalist id="drafter-models">
                  {models.map((item) => (
                    <option key={item} value={item} />
                  ))}
                </datalist>
                {models.length > 0 && (
                  <select
                    value={models.includes(model.trim()) ? model.trim() : ""}
                    onChange={(event) => setModel(event.target.value)}
                  >
                    <option value="">从拉到的 {models.length} 个模型里选一个…</option>
                    {models.map((item) => (
                      <option key={item} value={item}>
                        {item}
                      </option>
                    ))}
                  </select>
                )}
                <span className="hint">
                  「保存并拉取模型」只取列表，不替你选。选好（或手填）模型后再点「保存配置」，
                  这份配置才会生效；模型留空时起草接口返回 503。
                </span>
              </label>

              <label className="field">
                <span>API 密钥</span>
                <input
                  type="password"
                  autoComplete="new-password"
                  value={apiKey}
                  onChange={(event) => setApiKey(event.target.value)}
                  placeholder={
                    config?.saved.credential_configured
                      ? "已配置；留空则保持不变"
                      : keyConfigured
                        ? "环境中已有密钥；留空则继续使用它"
                        : "输入 API 密钥"
                  }
                />
              </label>

              {config?.saved.credential_configured && (
                <label className="check">
                  <input
                    type="checkbox"
                    checked={clearKey}
                    onChange={(event) => setClearKey(event.target.checked)}
                  />
                  清除界面上已保存的密钥
                </label>
              )}

              <label className="field">
                <span>起草超时（秒）</span>
                <input
                  type="number"
                  min={5}
                  max={180}
                  value={timeoutSeconds}
                  onChange={(event) => setTimeoutSeconds(Number(event.target.value))}
                />
                <span className="hint">5~180 秒。太短会在慢模型上误判超时，太长会占住请求。</span>
              </label>

              <div className="modal-actions">
                {config?.saved.base_url && (
                  <button
                    type="button"
                    className="btn ghost"
                    onClick={() => void clearAll()}
                    disabled={disabled}
                  >
                    {busy === "clear" ? "删除中…" : "删除界面配置"}
                  </button>
                )}
                <button type="submit" className="btn primary" disabled={disabled || !baseUrl.trim()}>
                  {busy === "save" ? "保存中…" : "保存配置"}
                </button>
                <button
                  type="button"
                  className="btn"
                  onClick={() => void runProbe()}
                  disabled={disabled || !baseUrl.trim() || !model.trim()}
                >
                  {busy === "probe" ? "测试中…" : "保存并测试工具调用"}
                </button>
              </div>
            </form>

            {error && (
              <p className="model-error" role="alert">
                {error}
              </p>
            )}
            {notice && <p className="model-notice small">{notice}</p>}

            {probe && (
              <div className={`probe-result ${probe.supported ? "ok" : "warn"}`}>
                <strong>{probe.supported ? "支持工具调用" : "未观察到工具调用"}</strong>
                <ul>
                  <li>模型：{probe.model || "（未知）"}</li>
                  <li>往返耗时：{probe.latency_ms} ms</li>
                  <li>finish_reason：{probe.finish_reason ?? "（未提供）"}</li>
                  <li>
                    返回的调用：
                    {probe.tool_calls.length ? probe.tool_calls.join("、") : "无"}
                  </li>
                </ul>
                {probe.content_preview && (
                  <p className="muted small">模型回了文字：{probe.content_preview}</p>
                )}
                <p className="muted small">
                  这次探测没有执行任何工具。起草流程本身不给模型工具，所以这个结果只代表
                  「将来能不能用」，不代表草稿会调用工具。
                </p>
              </div>
            )}
          </>
        )}

        <div className="modal-actions">
          <button type="button" className="btn ghost" onClick={onClose} disabled={busy !== "idle"}>
            关闭
          </button>
        </div>
      </div>
    </div>
  );
}
