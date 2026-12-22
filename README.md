# pxs1ud-sdr

PLEX **PX-S1UD**（Siano SMS2270 RIO）を広帯域 SDR として使うためのツール群です。基本波の選局範囲は **32.05–1,255.5 MHz** で、8 bit I/Q は `raw20` で最大 **20 Msps**、ADC の 12 bit をそのまま保持する可逆 `XOR24` は `full13` で最大 **13.6 Msps**（標準クロックの `full12` は公称 **12 Msps**）で取得できます。

- **主な機能**: 生 I/Q の記録・変換、`rtl_tcp` / SoapySDR 配信、Web スペクトラムアナライザ、音声復調、偽像を除外した実波スキャン
- **放送・航空無線**: CATV の ISDB-C（64-QAM / TSMF）を MPEG-2 TS に復調できます。ADS-B（1,090 MHz）受信には SoapySDR 経由で `dump1090-fa` を利用できます。
- **瞬時帯域**: `raw20` は中心周波数の前後 10 MHz（計 20 MHz）を取り込みます。最大 LPF 設定時の実測 −3 dB 帯域幅は **10.98 MHz** です（測定条件は [docs/hardware-limits.md](docs/hardware-limits.md#51-raw20-の瞬時帯域と周波数応答) を参照）。

## 対応ハードウェア

| モデル | USB ID | 状態 |
|---|---|---|
| **PLEX PX-S1UD**（Siano SMS2270 RIO） | `3275:0080` | 実機検証済み |
| **VASTDTV VT20** / **MyGica S270** | `3275:0080` | 実機未検証（同等・OEM 品。別 USB ID ロットは未対応） |

## インストール

### 必要な環境

- **必須**: Meson 1.3+、Ninja、C11 コンパイラ、Python 3.10+
- **USB 受信**: `pkg-config`、`libusb-1.0`、別途用意した純正ファームウェア `/lib/firmware/isdbt_rio.inp`（`SMS-ISDBT 07.03.09 RIO`）。受信サーバーは起動時に RAM 用オーバーレイを合成してロードします。
- **SoapySDR（任意）**: C++17 コンパイラ、SoapySDR 0.8+
- **Web 表示・変換・スキャン（任意）**: NumPy（`meson test` 実行時は SciPy も必要）

### ビルド手順

```sh
meson setup build --prefix /usr/local
meson compile -C build
meson test -C build
meson install -C build
```

インストールせずに試す場合は、各コマンドの先頭に `meson devenv -C build` を付けて実行してください。ビルドオプションの詳細は [docs/reference.md](docs/reference.md#ビルドオプションmesonoptions) にまとめています。

---

## 受信サーバーの起動（共通）

`pxs1ud-specan`、`pxs1ud-scan`、`pxs1ud-isdbc`、SoapySDR、SDR++ などのクライアントは、常駐サーバー `pxs1ud-rtl-tcp` を経由してチューナを共有します。起動時にファームウェアパッチが自動で適用され、複数クライアントから接続された場合は後から接続した側が制御権を引き継ぎます（後勝ち排他）。

```sh
pxs1ud-rtl-tcp \
  --host 127.0.0.1 \
  --rtl-tcp-port 1234 \
  --iq-port 1235 \
  --iq-unix /run/pxs1ud/pxs1ud-iq.sock
```

- 一般ユーザー権限で起動する場合は、`--iq-unix /run/user/1000/pxs1ud-iq.sock` のように書き込み可能なパスを指定してください。
- クライアント側で `--endpoint auto` を指定すると、`$XDG_RUNTIME_DIR/pxs1ud-iq.sock` → `/run/pxs1ud/pxs1ud-iq.sock` → `/run/user/<uid>/pxs1ud-iq.sock` → `localhost:1235` の順に接続先を探索します。

---

## CLI の基本的な使い方

| コマンド | 主な用途 |
|---|---|
| `pxs1ud-iq` | 単発のファームウェアロード・I/Q 録音・変換・標準出力配信（サーバー不要） |
| `pxs1ud-rtl-tcp` | `rtl_tcp`（`:1234`）およびネイティブ I/Q（`:1235` / Unix ソケット）の配信サーバー |
| `pxs1ud-specan` | ブラウザ動作のスペクトラムアナライザ＆音声復調（`:8074`） |
| `pxs1ud-scan` | 偽像・スプリアスを除外した実波スキャン CLI |
| `pxs1ud-isdbc` | CATV ISDB-C（64-QAM / TSMF）復調 → 188 バイト MPEG-2 TS 出力 |

### 生 I/Q の記録・配信（`pxs1ud-iq`）

USB デバイスへ直接アクセスするコマンドです。`pxs1ud-rtl-tcp` が起動中の場合は、先に停止してから実行してください。

```sh
pxs1ud-iq load                                                  # パッチをロード
pxs1ud-iq capture 482142857 iq_out --profile raw20 --lpf 7 --seconds 5
pxs1ud-iq decode iq_out iq_out.npz                              # complex64 NPZ へ変換
pxs1ud-iq stream 435000000 --profile raw12 > stream.iq          # 標準出力へ連続配信
pxs1ud-iq harmonic 1503400000 iq1503-h3 --order 3 --seconds 2   # 奇数次高調波（VHF/UHF LO）を SigMF 保存
```

### Web スペクトラムアナライザ（`pxs1ud-specan`）

```sh
# ローカル接続（起動後、ブラウザで http://127.0.0.1:8074/ を開く）
pxs1ud-specan --receiver /run/pxs1ud/pxs1ud-iq.sock

# SoapySDR 受信機（例: LDT-1S310U / SoapyMiri）を併用または単独で使う
pxs1ud-specan --receiver /run/pxs1ud/pxs1ud-iq.sock \
  --soapy "driver=soapyMiri,label=LDT-1S310U,transfer=BULK"

# リモートの pxs1ud-rtl-tcp へ SSH ポートフォワード経由で接続
ssh -NT -o ExitOnForwardFailure=yes -L 1235:127.0.0.1:1235 "$receiver_host"
pxs1ud-specan --receiver 127.0.0.1:1235
```

### 実波スキャン（`pxs1ud-scan`）

```sh
pxs1ud-scan 76M 108M                          # 通常スキャン（デュアル LO で偽像を除外）
pxs1ud-scan 40M 960M --json scan.json         # JSON 形式で出力
pxs1ud-scan 118M 137M --entropy --dwell 3.0   # 時間エントロピーで微弱波・バーストを探索
```

### SDR アプリ（SDR++ / GQRX / SoapySDR）

- **`rtl_tcp`**: `127.0.0.1:1234` に接続します。サンプルレートを `20000000` Hz に設定すると、`raw20` の符号なし 8 bit I/Q を受信できます。
- **SoapySDR**: デバイス引数に `driver=pxs1ud` を指定します。20 Msps なら `profile=raw20`、12 bit 取得なら `profile=full13`（13.6 Msps）や `profile=full12`（12 Msps）を選べます。
- **DC 除去**: Web 音声は既定で有効です。SoapySDR はデバイス引数 `dc_remove=true`、`rtl_tcp` はサーバー起動オプション `--rtl-dc-remove` で有効になります。[AM 受信時の注意点と適用範囲](docs/reference.md#dc-removal)も参照してください。
- **[I/Q 不平衡補正](docs/reference.md#iq-balance)** は受信中心の反対側に現れる鏡像を抑えます。Web のライブでは「解析」の「I/Q 不平衡補正」、SoapySDR では `iq_balance=true`、`rtl_tcp` では `--rtl-iq-balance` で有効にできます。既定はすべてオフです。
- **[スプリアス除去](docs/reference.md#spur-filter)** は DMA バンク周期、内部クロック高調波、USB 2.0 マイクロフレームに由来する周期成分・狭帯域スプリアスを抑えます。Web のライブでは「解析」の「スプリアス除去」、SoapySDR では `spur_filter=true`、`rtl_tcp` では `--rtl-spur-filter` で有効にできます。既定はすべてオフです。

```sh
SoapySDRUtil --find="driver=pxs1ud"
SoapySDRUtil --probe="driver=pxs1ud,endpoint=localhost:1235,profile=raw20"
```

- 独自の prefix にインストールした場合は、モジュールディレクトリを環境変数 `SOAPY_SDR_PLUGIN_PATH` に追加してください。
- 90 MHz の倍数付近（例: `91.8 MHz`）を受信する際は、クロックシフト回避のため `profile=raw14` を推奨します。

### CATV ISDB-C 単体復調（`pxs1ud-isdbc`）

```sh
pxs1ud-isdbc --endpoint auto --channel 435:0x1234 --b25 --seconds 10 --stats > output.ts
```

- `--channel <MHz|Hz|Cnn>[:<tsid>]`: 受信周波数と TSMF の TSID を指定
- `--b25`: B-CAS カード（`pcscd` + `libaribb25.so.0`）を使い、プロセス内で復号
- `--profile`: 入力プロファイルを指定（既定は `raw12`。選択肢は [docs/reference.md](docs/reference.md#pxs1ud-isdbc) を参照）

ゲイン（`--lna` / `--mixer` / `--pga`）、アナログ LPF（`--lpf`）、全プロファイル一覧、SoapySDR 仕様、ネイティブ JSON プロトコルは [docs/reference.md](docs/reference.md) を参照してください。

---

## mirakc / Mirakurun との連携（CATV ISDB-C）

あらかじめホスト側で `pxs1ud-rtl-tcp` を起動しておきます。なお、録画中に別の SDR クライアントから接続すると、後勝ち排他により録画が中断されるため注意してください。

### mirakc

同梱の [mirakc/mirakc-bs-config.yml](mirakc/mirakc-bs-config.yml) とラッパー `pxs1ud-isdbc-bs`（`--endpoint auto --b25` を既定付与）を使用します。周波数と TSID（`'423:0x1234'`）は契約している CATV 局の編成に合わせて書き換えてください。

```yaml
channels:
  - name: Cable BS
    type: BS
    channel: '423:0x1234'

tuners:
  - name: PX-S1UD ISDB-C
    types: [BS]
    command: >-
      /opt/bin/pxs1ud-isdbc-bs --channel {{{channel}}}
    decoded: true
```

- **コンテナで使う場合**: `/run/pcscd`、I/Q 用 Unix ソケットのディレクトリ、ホスト側の共有ライブラリ（`/opt/recisdb-host`）をコンテナへマウントし、`pxs1ud-isdbc` と `pxs1ud-isdbc-bs` を `/opt/bin/` 等に配置します。
- **ホストで直接実行する場合**: `command` に `pxs1ud-isdbc --endpoint auto --b25 --channel {{{channel}}}` をそのまま指定できます。

### Mirakurun

`pxs1ud-isdbc` は標準出力へ 188 バイト MPEG-2 TS を連続出力するため、Mirakurun のチューナコマンドからも呼び出せます（以下は設定例であり、Mirakurun 本体での実機動作は未検証です）。

`tuners.yml`（`--b25` でプロセス内復号する例。Mirakurun 側の `decoder` を使う場合は `--b25` を外し、`decoder: arib-b25-stream-test` を追加します）:

```yaml
- name: PX-S1UD-ISDB-C
  types:
    - BS
  command: /usr/local/bin/pxs1ud-isdbc --endpoint auto --channel <channel> --b25
  isDisabled: false
```

`channels.yml`:

```yaml
- name: Cable BS
  type: BS
  channel: '423:0x1234'
```

---

## dump1090 との連携（ADS-B / Mode S）

### 方法 1: `dump1090-fa` + SoapySDR 直結（推奨）

`SOAPYSDR=yes` でビルドした上流 `flightaware/dump1090`（実行ファイル名 `dump1090`）から、`driver=pxs1ud` で直接 **2.4 Msps `CS16`** を受信できます。既定の `profile=auto` では `full2p4`（PLL2 直接分周 2.4 Msps、12 bit 可逆 `XOR24`、約 **7.2 MB/s**、クライアント側 FIR なし）が選ばれるため、ローカル Unix ソケットだけでなく LAN 経由でも低負荷で動作します。

```sh
# DC 除去を有効化（full2p4 / 2.4 Msps 12 bit 直接取得、手動ゲイン最大 41.5 dB）
dump1090 --device-type soapy \
  --device "driver=pxs1ud,endpoint=/run/pxs1ud/pxs1ud-iq.sock,dc_remove=true" \
  --bandwidth 5000000 --quiet --stats

# AGC を使う場合
dump1090 --device-type soapy \
  --device "driver=pxs1ud,endpoint=/run/pxs1ud/pxs1ud-iq.sock,dc_remove=true" \
  --bandwidth 5000000 --enable-agc --quiet --stats
```

※一部ディストリビューションのパッケージ版 `dump1090` は `SOAPYSDR` 無効でビルドされています。その場合は上流ソースを `SOAPYSDR=yes` でビルドするか、下の方法 2 を利用してください。

### 方法 2: SoapySDR 無効の `dump1090`（`rtl_tcp` ポートからパイプ入力）

`pxs1ud-rtl-tcp` の `:1234`（`full2p4` を `2.4 Msps UC8` へ変換、約 4.8 MB/s）から読み出したストリームを `dump1090 --ifile - --iformat UC8` へ渡します。

```sh
python3 -c '
import socket, struct, sys
s = socket.create_connection(("127.0.0.1", 1234))
s.recv(12, socket.MSG_WAITALL)  # RTL0 ヘッダを読み捨て
s.sendall(struct.pack(">BI", 2, 2_400_000) + struct.pack(">BI", 1, 1_090_000_000) + struct.pack(">BI", 3, 0))
out = sys.stdout.buffer
while (buf := s.recv(65536)):
    out.write(buf)
' | dump1090 --ifile - --iformat UC8 --quiet --stats
```

---

## 詳細ドキュメント

- [docs/reference.md](docs/reference.md) — ビルドオプション、I/Q プロファイル、ゲイン / LPF、各ツール詳細、SoapySDR 仕様、ネイティブ JSON プロトコル
- [docs/hardware-spec.md](docs/hardware-spec.md) — SoC・RF・USB・メモリマップ・確定済みレジスタ仕様書
- [docs/hardware-limits.md](docs/hardware-limits.md) — サンプルレート上限、USB 2.0 実効帯域、ARC700 処理時間、RF / IF 特性、受信確認済み周波数

## ライセンス

ソースコードは [Apache-2.0](LICENSE-APACHE) または [MIT](LICENSE-MIT) のデュアルライセンスです。

USB 受信ライブラリは `libusb-1.0`（LGPL-2.1-or-later）へ動的リンクし、`pxs1ud-isdbc` は `--b25` 指定時のみ `dlopen("libaribb25.so.0")` を呼び出します。各外部ライブラリにはそれぞれのライセンスが適用されます。

Unless you explicitly state otherwise, any contribution intentionally submitted for inclusion in the work by you, as defined in the Apache-2.0 license, shall be dual licensed as above, without any additional terms or conditions.
