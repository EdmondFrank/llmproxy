{:ok, _} = Application.ensure_all_started(:hackney)
Exhub.HTTP.Pools.setup()

req = %ReverseProxyPlug.HTTPClient.Request{
  method: :get,
  url: "http://127.0.0.1:#{System.fetch_env!("MOCK_PORT")}/v1/bench",
  headers: [],
  body: "",
  options: []
}

values =
  for _ <- 1..110 do
    {us, 65536} =
      :timer.tc(fn ->
        {:ok, stream} = Exhub.ProxyClient.request_stream(req)

        Enum.reduce(stream, 0, fn
          {:chunk, data}, size -> size + byte_size(data)
          {:error, _}, _ -> raise "transport error"
          _, size -> size
        end)
      end)

    us
  end

sorted = values |> Enum.drop(10) |> Enum.sort()
IO.puts("ProxyClient p50=#{Enum.at(sorted, 49)}us p95=#{Enum.at(sorted, 94)}us")
