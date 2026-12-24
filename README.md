# Horizon 图标库工具

存放 Horizon 的物品、流体、源质图标导出处理、建库与分发包生成脚本。图标库单独分发，不内置进入源码仓库。

## 环境

- Python 3。
- `build_fluid_icons.py` 需要 Pillow；其余脚本仅依赖标准库。
- 游戏客户端需要安装 Horizon 模组客户端部分。

## 游戏内导出

进入世界并等待 NEI 物品面板加载完成后执行：

| 指令 | 用途 |
|---|---|
| `/horizonicons dump all [尺寸]` | 导出全部三类图标数据 |
| `/horizonicons dump items [尺寸]` | 导出物品图标与清单 |
| `/horizonicons dump fluids` | 导出流体颜色表与图集快照 |
| `/horizonicons dump aspects` | 导出源质颜色与贴图路径表 |
| `/horizonicons dumpicons [list] [尺寸]` | 兼容入口，等同 `dump items` |
| `/horizonicons dumpcolors` | 兼容入口，等同 `dump fluids aspects` |

旧入口 `/aemobileicons` 继续可用。导出产物写入游戏目录 `dumps/aemobile/`，保持与既有数据格式兼容。

## 建库

```bash
python update_packs.py --note "版本说明"
```

该命令按配置读取导出目录、客户端资源与汉化文件，生成物品、流体、源质数据库并同步校验值。

实际导出与资源路径通过首次运行的 `--save-config` 写入 `pack_config.json`；该文件不纳入仓库。更换运行环境只需修改该配置或命令行参数。

## 打包与分发

```bash
python pack_icons.py --out <更新目录> --mode all
python verify_pack.py --out <更新目录> --items <物品库路径>
```

支持 `single` 整包分发、`sharded` 按模组与稳定散列分片，以及 `all` 同时生成两种清单。

## 配置包与内置包

`make_bundle.py` 生成可导入 HorizonApp 的服务器与图标源配置包。`embed_pack.py` 可将本地图标库写入指定 App 构建目录，`--restore` 还原工作区；生成的数据文件不进入版本控制。

## 许可
MIT。
