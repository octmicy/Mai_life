# 麦生活的位置接口与衣橱联动（v1.28.0）

两个方向分别控制。其他插件想知道麦麦当地的日期或城市，只需调用麦生活的 `get_location`；不必安装衣橱，也不用打开生图联动。反过来，只有希望麦麦按当天穿搭出图时，才需要开启 `[linkage].wardrobe_enabled` 并安装提供穿搭接口的衣橱。

## 衣橱或其他插件 → 麦生活：读取当地时间与城市

公开接口 `maibot-community.mai-life.get_location`，版本 `"1"`，无参数。调用方在 manifest 的 `capabilities` 中声明 `api.call`。当前宿主 SDK 的 `ctx.api.call` 已取出目标 API 的返回值：

```python
location = await ctx.api.call("maibot-community.mai-life.get_location", version="1")
if location["success"]:
    local_day = location["data"]["local_date"]  # 用麦生活所在地的日期取今日穿搭
```

成功示例（坐标来自天气缓存，不为这次调用发起定位或天气请求）：

```json
{"success": true, "error": null, "data": {"timezone": "Asia/Shanghai", "utc_offset": "+08:00", "city": "Shanghai", "resolved_name": "上海", "latitude": 31.23, "longitude": 121.47, "local_date": "2026-12-07", "local_time": "17:20"}}
```

`city` 是麦生活配置的城市，不是聊天用户的位置。未解析城市时 `resolved_name` 可以是空字符串，经纬度可以为 `null`；日期和时区仍可使用。`[linkage].share_location` 默认 `true`。关闭后，此接口只返回 `{"success":false,"error":"location_sharing_disabled","data":null}`；不返回部分字段。

## 麦生活 → 衣橱：读取今日穿搭（衣橱 v0.4.5 起）

麦生活探测插件 `github.nethielchou.mai-wardrobe`，通过 `await ctx.api.call("github.nethielchou.mai-wardrobe.get_today_outfit", version="1")` 读取今日穿搭，不传业务参数。接口已在[衣橱 v0.4.5](https://github.com/NethielChou/maibot-wardrobe/releases/tag/v0.4.5) 发布，见[作者给出的实际返回](https://github.com/octmicy/Mai_life/issues/39#issuecomment-7473701206)。注意两个方向的字段不同：**衣橱穿搭在 `result`，麦生活位置在 `data`**。以下是精简的穿搭示例：

```json
{"success":true,"result":{"date":"2026-12-07","available":true,"items":[{"slot":"onepiece","name":"交领长裙","color":"竹青","hex":"#6f8f6a"}],"styling":{"hair":"白丝带挽发"},"palette":["#6f8f6a"]}}
```

只有 `available: true` 且存在公开单品时才生成穿搭描述，最多 200 字：取可见服饰名称与色值、发型、妆容和色板，不取搭配手记 `reason`、`detail` 或贴身槽位。`available: false`（包括今天还没有穿搭或只有贴身层）即不附加穿搭。

`wardrobe_enabled` 开启后，参考图直发前取最新穿搭，文字引导可用 5 分钟内的缓存；单次读取最多等 2.5 秒。未安装、版本过旧或调用失败都不阻断原有生图。关闭联动后，缓存中的穿搭也不再进入提示。
