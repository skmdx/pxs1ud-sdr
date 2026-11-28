# pxs1ud-sdr

PLEX PX-S1UD（USB ID `3275:0080`、Siano SMS2270 RIO）向けの広帯域生 I/Q 受信・配信ツール群および J.83 Annex C（ISDB-C）64-QAM 復調器です。

利用者が用意した純正ファームウェア `SMS-ISDBT 07.03.09 RIO`（`/lib/firmware/isdbt_rio.inp`）と、ビルド時にソースからアセンブルした RAM オーバーレイ（`ISDB-IQ7`）をホストメモリ上で合成し、受信機の揮発 SRAM へウォームロードして動作します。純正ファームウェアおよび生成済みバイナリは一切同梱しません。

## プロファイル一覧

| プロファイル | 標本レート | 量子化 | ワイヤ帯域 | 主な用途 |
|---|---:|---:|---:|---|
| `raw14` | 14.8 Msps | 8 bit | 29.6 MB/s | 最広帯域（隣接 2 波同時受信・広帯域観測）。取得中のみ `PLL2` を 222 MHz へ切替 |
| `full12` | 12.0 Msps | 12 bit | 36.0 MB/s | 最大ダイナミックレンジ（無損失 `XOR24`、標準出力展開時は 48 MB/s） |
| `raw12` | 12.0 Msps | 8 bit | 24.0 MB/s | ライブ配信・単一チャンネル復調の既定プロファイル |
| `fir4` | 6.0 Msps | 8 bit | 12.0 MB/s | デバイス内 4 タップ対称 FIR 間引き |
| `stride` | 12.0 Msps ÷ 間引き比 | 8 bit | 6.0–24.0 MB/s | 録画の既定プロファイル（間引き比 `1–4`、ビットシフト `0–4`） |

8-bit 経路の CDC 上限（`14.8 Msps`）、12-bit 経路の USB 2.0 HIF 転送上限（`12.0 Msps`）、ARC700 リアルタイム設計、および RF/IF 通過帯域の詳細は [docs/hardware-limits.md](docs/hardware-limits.md) を参照してください。

## 必要環境とビルド

- **必須**: Meson 1.3 以降、Ninja、C11 コンパイラ、Python 3.10 以降
- **USB 受信ホスト**（`-Dusb=auto`、既定）: `pkg-config`、`libusb-1.0`、および `/lib/firmware/isdbt_rio.inp`
- **Web スペクトラム表示・録画デコード**: NumPy（ホスト単体試験 `meson test` には加えて SciPy）

```sh
meson setup build --prefix /usr/local
meson compile -C build
meson test -C build
meson install -C build
```

インストールせずにビルドディレクトリから実行する場合は `meson devenv -C build` を使います。

主なビルドオプション（`meson.options`）:

- `-Dusb=auto|enabled|disabled`: USB 受信ライブラリと `pxs1ud-rtl-tcp` のビルド有無（復調・表示専用ホストでは `disabled` 可）
- `-Disdbc=true|false`: 単体 C 復調器 `pxs1ud-isdbc` と `mirakc` 用ラッパー `pxs1ud-isdbc-bs` のビルド有無
- `-Dspecan=auto|enabled|disabled`: Web スペクトラムアナライザ `pxs1ud-specan` の導入有無（`auto` は `numpy` 検出時に有効）
- `-Dnative_cpu=auto|enabled|disabled`: ネイティブビルド時の `-march=native` 適用制御（配布パッケージ作成時は `disabled`）
- `-Dfirmware_stock` / `-Dghidra_processor` / `-Darc_tool_prefix`: ARC binutils・`unidasm`・PyGhidra を用いたオプションのファームウェア逆アセンブル・エミュレーション検証スイート（`firmware`）を有効化

## 基本操作（`pxs1ud-iq`）

```sh
# 揮発 SRAM へのオーバーレイ適用（別パスの原本を使う場合は --stock FILE）
pxs1ud-iq load

# 検証付き生キャプチャの保存と complex64 NPZ への変換
pxs1ud-iq capture 435000000 recording --profile raw14 --seconds 5
pxs1ud-iq decode recording recording.npz

# 符号付き交互 I/Q（full12 は int16 LE、他は int8）の標準出力ストリーム
pxs1ud-iq stream 435000000 --profile raw12 > stream.iq
```

取得長は `--seconds`（秒、端数は 1 物理面単位で切り上げ、有限取得は最長 340 秒）または `--banks`（物理 DMA 面数）で指定します。`stream` で長さを省略すると `Ctrl-C` まで継続します。

## ネットワーク配信とスペクトラムアナライザ

### `pxs1ud-rtl-tcp`

1 台の受信機を標準 `rtl_tcp` クライアント（SDR++ / GQRX 等、既定 `:1234`）とネイティブ I/Q クライアント（既定 `:1235` および任意の `--iq-unix PATH`）で排他共有します。起動時に未適用であればオーバーレイを自動ロードします（原本パス変更は `--stock FILE`）。

```sh
pxs1ud-rtl-tcp --host 127.0.0.1 --rtl-tcp-port 1234 --iq-port 1235 --iq-unix /run/user/1000/pxs1ud-iq.sock
```

- **選局範囲**: `32.05–1,255.5 MHz`（既知の VCO 未ロック区間 `314 MHz` 以上 `356 MHz` 未満は掃引時に自動スキップ）
- **`rtl_tcp` ポート**: 符号なし 8-bit 交互 I/Q を出力し、要求標本レートを最寄りの対応レート（1 / 1.2 / 1.5 / 2 / 2.4 / 3 / 6 / 12 / 14.8 Msps）に合わせます。

### `pxs1ud-specan`

ブラウザ上で動作するリアルタイム PSD・ウォーターフォール・広帯域掃引アナライザです（既定 `http://127.0.0.1:8074/`）。リモート受信機へは SSH ポート転送経由で接続できます。

```sh
ssh -NT -o ExitOnForwardFailure=yes -L 1235:127.0.0.1:1235 "$receiver_host"
pxs1ud-specan --receiver 127.0.0.1:1235
```

ライブ表示（全 5 プロファイルおよび 1–3 Msps FIR サブスパン）、広帯域スティッチ掃引、Max/Min Hold、マーカ差分計測、実測 IF 相対利得の逆補償に対応します。公開待受けアドレスは `--host`（複数指定可）で変更できます。

### ネイティブ I/Q プロトコルとワイヤ形式

ネイティブポートは改行終端 JSON で制御します。接続直後に `ready` または `busy` を返し、`stream`（`hz`）または `sweep`（`start_hz`, `stop_hz`, `step_hz`, `banks`）要求（共通引数: `profile`, `decim`, `shift`, `ppm`, `id`）に対して `start`、生ペイロード `n` バイトを伴う `data`、確定面数と終了コードを示す `terminal`、および `end` を返します。

| `format` | 対象プロファイル | ワイヤ表現 |
|---:|---|---|
| `0` | `stride`（`shift` 0–3） | 符号付き 8-bit `I0 Q0 I1 Q1` |
| `1` | `fir4` | オフセットバイナリ 8-bit `I0 I1 Q0 Q1` |
| `2` | 旧世代互換（`ISDB-IQ3`） | 符号付き 8-bit `I0 I1 Q0 Q1` |
| `3` | `raw12`、`raw14`、`stride`（`shift=4`） | 32-bit LE 語を右 4-bit 回転すると符号付き `I0 I1 Q0 Q1` |
| `4` | `full12` | `XOR24`（4 複素標本＝96 bit を 3 個の 32-bit LE 語へ無損失格納） |

## ISDB-C 復調と `mirakc` 連携（`pxs1ud-isdbc`）

単体 C 復調器 `pxs1ud-isdbc` はネイティブ I/Q サーバから `raw12`（既定）、`raw14`、または `full12` を受信し、J.83 Annex C（5.274 MBd・64-QAM）の復調と TSMF（JCTEA STD-007、PID `0x002F`）からの指定 TS 分離を行って 188 バイト MPEG-2 TS を標準出力へ書き出します。

```sh
pxs1ud-isdbc --endpoint auto --channel 435:0x1234 --b25 --seconds 10 --stats > output.ts
```

- `--endpoint <host:port|/path|auto>`: 接続先（`auto` はローカル Unix ソケットを優先し、なければ `127.0.0.1:1235` を使用）
- `--b25`: 選局・復調と並行してスマートカードを初期化し、`libaribb25.so.0` の動的ロードにより同一プロセス内で復号
- `--seconds <sec>`: 正値で有限時間取得（欠落や対象 TS 未検出時は非ゼロ終了）、省略または `0` で連続受信
- `--stats`: 終了時に CFO・MER・Reed-Solomon 訂正数・TSMF 統計を JSON で標準エラーへ出力

`mirakc` コンテナ連携用のラッパー `pxs1ud-isdbc-bs` と設定例 `mirakc-bs-config.yml` が付属します。コンテナへ `/run/pcscd`・Unix ソケットディレクトリ・ホスト共有ライブラリ（`/opt/recisdb-host`）をマウントし、`pxs1ud-isdbc` と `pxs1ud-isdbc-bs` を配置して利用します。

## ライセンス

ソースコードは [Apache-2.0](LICENSE-APACHE) または [MIT](LICENSE-MIT) のデュアルライセンスです（利用者が選択可能）。

USB 受信ライブラリは `libusb-1.0`（LGPL-2.1-or-later）へ動的リンクし、`pxs1ud-isdbc` は `--b25` 指定時のみ `dlopen("libaribb25.so.0")` を呼び出します。各外部ライブラリにはそれぞれの配布ライセンスが適用されます。

Unless you explicitly state otherwise, any contribution intentionally submitted for inclusion in the work by you, as defined in the Apache-2.0 license, shall be dual licensed as above, without any additional terms or conditions.
