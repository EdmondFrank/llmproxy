# Evaluated read-only in ExHub via release RPC. No credential getters or request logs.
alias Exhub.{LLMModels, ProxyPlug}
alias Exhub.Router.{Config, Settings, TokenPool}

models = LLMModels.all_models() |> Enum.uniq() |> Enum.sort()
base = Config.default_upstream()
proxy = URI.parse(Config.get_proxy())

safe_proxy =
  if proxy.host in ["localhost", "127.0.0.1"] and proxy.scheme in ["http", "https"] and
       is_nil(proxy.userinfo) and proxy.path in [nil, "", "/"] and is_nil(proxy.query) and
       is_nil(proxy.fragment), do: "#{proxy.scheme}://#{proxy.host}:#{proxy.port}"

routes =
  for model <- models, endpoint <- [:chat, :responses, :messages] do
    {url, use_proxy} =
      case endpoint do
        :chat -> {Config.get_model_target(model), Config.use_proxy_for_model?(model)}
        :responses -> {Config.get_responses_target(model), Config.use_proxy_for_responses?(model)}
        :messages -> {Config.get_anthropic_target(model), Config.use_proxy_for_model?(model)}
      end

    uri = URI.parse(url)

    true =
      uri.scheme == "https" and is_nil(uri.userinfo) and is_nil(uri.query) and
        is_nil(uri.fragment)

    provider =
      if endpoint == :responses,
        do: Config.responses_provider_for_model(model),
        else: Config.provider_for_model(model)

    name =
      cond do
        url == base ->
          :giteeai

        url == "https://api.minimax.cn/anthropic/v1" ->
          :minimaxi

        true ->
          Enum.find_value(LLMModels.providers(), fn {name, target} ->
            if url == target, do: name
          end)
      end

    true = not is_nil(name)
    protocol = if endpoint == :messages, do: :anthropic, else: :openai
    headers = if url == base, do: Settings.headers(model, protocol), else: []
    # Only known, non-secret flags and numeric package identifiers are portable.
    safe =
      for {k, v} <- headers,
          key = String.downcase(k),
          is_binary(v),
          (key == "x-failover-enabled" and v in ["true", "false"]) or
            (key in ["x-package", "x-package-id"] and Regex.match?(~r/^\d{1,12}$/, v)),
          do: %{name: key, value: v}

    flags =
      if url == base and Config.provider_for_model(model) == :giteeai and
           not Enum.any?(safe, &(&1.name == "x-failover-enabled")),
         do: [%{name: "x-failover-enabled", value: "true"} | safe],
         else: safe

    %{
      model: model,
      target: Config.resolve_model_alias(model),
      endpoint: endpoint,
      provider: name,
      source: provider,
      protocol: protocol,
      base_url: url,
      use_proxy: use_proxy,
      pool:
        url == base and TokenPool.enabled?() and model in LLMModels.giteeai_models() and
          model not in LLMModels.minimax_models(),
      headers: flags,
      omitted_headers: length(headers) - length(safe),
      effort: Settings.reasoning_effort(model, Config.provider_for_model(model))
    }
  end

# Synthetic fixtures only; avoid capturing actual traffic or cache data.
fixtures =
  for model <-
        Enum.uniq(
          models ++
            [
              "qwen3.6-flash--no-think+effort-medium",
              "qwen3.6-flash--think",
              "qwen3.6-flash--no-keep-think",
              "qwen3.6-flash--kv-test=true"
            ]
        ) do
    body = %{
      "model" => model,
      "messages" => [
        %{"role" => "developer", "content" => "fixture"},
        %{"role" => "user", "content" => "Reply OK"}
      ],
      "stream" => false
    }

    conn =
      Plug.Test.conn(:post, "/openai/v1/chat/completions")
      |> Plug.Conn.put_req_header("content-type", "application/json")
      |> Map.put(:body_params, body)

    expected = ProxyPlug.build_request_body(conn, "", []) |> Jason.decode!()
    %{input: body, expected: expected}
  end

snapshot = %{
  models: models,
  provider_order: Settings.provider_order(),
  weights: TokenPool.weights(),
  timeout: Config.get_timeout(),
  proxy: safe_proxy,
  routes: routes,
  fixtures: fixtures
}

IO.puts("LLMPROXY_EXPORT:" <> Base.encode64(Jason.encode!(snapshot)))
