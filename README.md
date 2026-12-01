# pxs1ud-sdr

PLEX PX-S1UD（USB ID `3275:0080`、Siano SMS2270 RIO）で広帯域 I/Q キャプチャ・ネットワーク配信を行うツールと、J.83 Annex C（ISDB-C）64-QAM 復調器の実装です。

リポジトリには純正ファームウェアやビルド済みバイナリを含めていません。ビルド時にソースからアセンブルした RAM パッチ（`ISDB-IQ11`）を、実行環境の `/lib/firmware/isdbt_rio.inp`（`SMS-ISDBT 07.03.09 RIO`）へメモリ上で合成してチューナの SRAM にロードします。

## プロファイル一覧

| プロファイル | サンプルレート | ビット幅 | USB 転送レート | 主な用途 |
|---|---:|---:|---:|---|
| `raw14` | 14.8 Msps | 8 bit | 29.6 MB/s | 最大帯域幅（隣接 2 波の同時受信・広帯域観測向け。取得中のみ `PLL2` を 222 MHz で駆動） |
| `full12` | 12.0 Msps | 12 bit | 36.0 MB/s | ADC 12 bit の可逆パック取得（`XOR24` 形式、`stream` 出力時は 16 bit 展開で 48 MB/s） |
| `raw12` | 12.0 Msps | 8 bit | 24.0 MB/s | ストリーミング配信・1 チャンネル復調のデフォルト |
| `fir4` | 6.0 Msps | 8 bit | 12.0 MB/s | チューナ側の 4 タップ対称 FIR フィルタによる 1/2 間引き |
| `stride` | 12.0 Msps ÷ 間引き比 | 8 bit | 6.0–24.0 MB/s | `capture` コマンドのデフォルト（間引き比 `1–4`、ビットシフト `0–4`） |

各プロファイルの上限レートを決めるハードウェア上の制約（クロック乗せ換え境界、USB 2.0 実効帯域、ARC700 の処理時間、RF/IF フィルタ特性）については [docs/hardware-limits.md](docs/hardware-limits.md) にまとめています。

## 必要環境とビルド

- **必須**: Meson 1.3 以降、Ninja、C11 コンパイラ、Python 3.10 以降
- **USB 受信を使う場合**（`-Dusb=auto`、デフォルト）: `pkg-config`、`libusb-1.0`、`/lib/firmware/isdbt_rio.inp`
- **Web スペクトラムアナライザ・キャプチャデータの変換（`decode`）・高調波受信（`harmonic`）**: NumPy（`meson test` 実行時は SciPy も必要）

```sh
meson setup build --prefix /usr/local
meson compile -C build
meson test -C build
meson install -C build
```

インストールせずにビルドディレクトリから試す場合は `meson devenv -C build` を使います。

主なビルドオプション（`meson.options`）:

- `-Dusb=auto|enabled|disabled`: USB 受信ライブラリと `pxs1ud-rtl-tcp` のビルド切り替え（復調や表示のみ行うマシンでは `disabled` 指定可）
- `-Disdbc=true|false`: ISDB-C 復調コマンド `pxs1ud-isdbc` と `mirakc` 連携ラッパー `pxs1ud-isdbc-bs` のビルド切り替え
- `-Dspecan=auto|enabled|disabled`: NumPy ベースの Web スペクトラムアナライザ `pxs1ud-specan` と実波スキャナ `pxs1ud-scan` をインストールするか（`auto` は `numpy` 検出時に有効）
- `-Dnative_cpu=auto|enabled|disabled`: `-march=native` の付与（配布用パッケージを作る場合は `disabled`）
- `-Dfirmware_stock` / `-Dghidra_processor` / `-Darc_tool_prefix`: ファームウェアの逆アセンブル・エミュレーション検証テスト（`firmware` スイート）で使う外部ツールの指定

## 基本操作（`pxs1ud-iq`）

```sh
# パッチ済みファームウェアをデバイスへロード（別パスの純正ファームウェアを使う場合は --stock FILE）
pxs1ud-iq load

# 生 I/Q データのファイル保存（capture.json 付き）と complex64 NPZ への変換
pxs1ud-iq capture 435000000 iq_out --profile raw14 --seconds 5
pxs1ud-iq decode iq_out iq_out.npz

# インターリーブ形式の符号付き I/Q（full12 は int16 LE、それ以外は int8）を標準出力へ出力
pxs1ud-iq stream 435000000 --profile raw12 > stream.iq
```

取得時間は `--seconds`（秒指定、端数は 1 バンク単位で切り上げ、最大 340 秒）または `--banks`（DMA バンク数）で指定します。`stream` で長さを省略すると `Ctrl-C` で止めるまで出力し続けます。

`capture`、`stream`、`harmonic`、`pxs1ud-scan` は `--pga 6..89` でベースバンドのアナログゲインを固定できます。最小のコード6を基準に1段あたり約0.5 dBです。省略または `--pga 0` は純正の自動設定です。LNA とミキサーは純正の制御に従います。強い入力ではゲインを上げるとクリップします。Web アナライザでは PGA 欄に同じコードを入力し、空欄で自動に戻せます。

335 MHz に直接同調して I/Q を記録するには、受信機を接続したホストで次のコマンドを実行します。

```sh
pxs1ud-iq capture 335000000 iq335 --profile raw12 --seconds 2
pxs1ud-iq decode iq335 iq335.npz
```

高調波受信と比較するには `pxs1ud-iq harmonic 335000000 iq335-h3 --seconds 2` を使います。VHF 局発の3次混合で得た I/Q の周波数軸を補正し、複素 float32 を SigMF 形式で保存します。公称は 3 Msps で、記録の `core:sample_rate` に選局後の実効レートを格納します。`--order 5` または `--if-hz` で局発を変えて比較できます。

## ネットワーク配信とスペクトラムアナライザ

### `pxs1ud-rtl-tcp`

標準の `rtl_tcp` クライアント（SDR++、GQRX など、デフォルト `:1234`）とネイティブ I/Q クライアント（デフォルト `:1235`、`--iq-unix PATH` で Unix ドメインソケットも併用可）向けに待ち受けます。同時接続は 1 クライアントずつの排他制御です。起動時にパッチ未適用であれば自動でロードします（ファームウェアのパス指定は `--stock FILE`）。

```sh
pxs1ud-rtl-tcp --host 127.0.0.1 --rtl-tcp-port 1234 --iq-port 1235 --iq-unix /run/user/1000/pxs1ud-iq.sock
```

- **受信周波数範囲**: `32.05–1,255.5 MHz`。335 MHz 帯も通常のスイープに含まれます。
- **`rtl_tcp` ポート**: 符号なし 8 bit のインターリーブ I/Q を出力します。要求されたサンプルレートは最寄りの対応値（1 / 1.2 / 1.5 / 2 / 2.4 / 3 / 6 / 12 / 14.8 Msps）に丸められます。
- ゲインモードを手動にすると、`rtl_tcp` のゲイン値（最小からの相対 dB）またはゲインインデックスで PGA を調整できます。自動に戻すと純正設定に復帰します。
- ネイティブ I/Q の要求には `pga` を指定できます。選局に成功した `start` の `effective_rate_num / effective_rate_den` は実効サンプルレート、`rate_num / rate_den` はプロファイルの公称値です。`capture.json` の `rate_num / rate_den` は実効値です。Web アナライザとスキャンは実効値で周波数を計算します。

### `pxs1ud-specan`

ブラウザで波形を確認できるリアルタイム PSD・ウォーターフォール・広帯域スイープ対応のスペクトラムアナライザです（デフォルト `http://127.0.0.1:8074/`）。別マシンの `pxs1ud-rtl-tcp` にも SSH ポートフォワード経由で接続できます。

```sh
ssh -NT -o ExitOnForwardFailure=yes -L 1235:127.0.0.1:1235 "$receiver_host"
pxs1ud-specan --receiver 127.0.0.1:1235
```

固定周波数でのリアルタイム表示（全 5 プロファイルおよび 1–3 Msps の狭帯域 FIR 表示、一過性オーバーラン・切断時の自動再接続復帰付き）、周波数帯を繋ぎ合わせる広帯域スイープ、Max/Min Hold、2 点マーカでの周波数・レベル差読み取り、1×–64× 周波数ズーム／パン、実測値に基づく IF 帯域補正に加え、**クリーン表示**（リアルタイム時の DC・無変調スプリアス除去、広帯域スイープ時のデュアル LO 最小包絡線＋実波一覧表示）、**エントロピースキャン**（マルチ秒 STFT の時間エントロピー $Z_t$（σ）可視化・内蔵クロック／SSC コーム／水晶高調波の自動除外・検出波一覧からのワンタップ復調移動）、および **ブラウザ音声復調**（WFM / NFM / AM / USB / LSB、48 kHz Web Audio 再生、クリック選局・スケルチ対応）を備えています。待受けアドレスは `--host`（複数指定可）で変更できます。

### `pxs1ud-scan`

ネイティブ I/Q ポート（デフォルト `127.0.0.1:1235`）を用いて指定帯域をデュアル LO オーバーラップで掃引し、熱雑音・DC リーク・I/Q イメージ・LO 高調波折り返し・無変調クロック系スプリアス・実 RF 高調波（2〜5 次）を機械的に除外して実波のみを一覧出力する CLI です。

```sh
pxs1ud-scan 76M 108M
pxs1ud-scan 380M 476M --show-rejected
pxs1ud-scan 40M 960M --json scan.json
# 数秒間 STFT ＋時間エントロピーで微弱変調波・間欠バーストを探索
pxs1ud-scan 118M 137M --entropy --dwell 3.0
pxs1ud-scan --entropy --pga 18 --dwell 5 398M 400M
```

全周波数を異なる 2 つ以上の中心周波数（LO）から観測して最小包絡線をとることで LO 依存ゴースト（`4·f_LO − f_UHF` の 3 次高調波折り返しや I/Q イメージ）を除去し、さらに狭帯域集中度とフレーム間電力変動係数による無変調 CW／クロック系スプリアス判定、帯域内および帯域外プローブ（`f/2`・`f/3`）による高調波判定を行います。`--entropy` 指定時は各 LO で数秒間連続受信（既定 `3.0s`, `FFT=8192`）し、下位パーセンタイル基準で AGC 変動および広帯域占有の影響を除去した時間方向シャノンエントロピー $H_t(f)$ の低下量（`--z-threshold`, 既定 `5.0σ`）と複数 IF オフセット照合・チャネル電力エントロピー判定に加え、受信機内蔵クロック（`k·SYSclk`・`raw14` Band 1 コーム）・周期的 SSC 変調コーム・ホスト水晶高調波の自動除外および広帯域／セルラー断片の結合を行い、平均 SNR 0 dB 前後の微弱変調波・短時間バーストを抽出します。`--profile auto`（既定）では通常スキャン時に `raw12` を基本としつつ、`sel=8` でクロックシフトが発生する 90 MHz 倍数帯（84–96 / 175–185 / 265–275 MHz 等）のみ自動で `raw14` へ切り替え、`--entropy` 時は連続ストリーミングに強くクロックシフトの影響を受けない `raw14` を既定で使用します。

### ネイティブ I/Q プロトコルとデータ形式

ネイティブポート（デフォルト `:1235`）は 1 行 1 JSON でやり取りします。接続するとまず `ready` または `busy` が返り、`stream`（`hz`）や `sweep`（`start_hz`, `stop_hz`, `step_hz`, `banks`）リクエスト（共通項目: `profile`, `decim`, `shift`, `ppm`, `id`）を送ると、`start`、直後に `n` バイトの生データが続く `data`、取得バンク数と終了コードを持つ `terminal`、最後に `end` が順に返ります。

| `format` | 対象プロファイル | データ形式 |
|---:|---|---|
| `0` | `stride`（`shift` 0–3） | 符号付き 8 bit `I0 Q0 I1 Q1` |
| `1` | `fir4` | オフセットバイナリ 8 bit `I0 I1 Q0 Q1` |
| `2` | 旧版互換（`ISDB-IQ3`） | 符号付き 8 bit `I0 I1 Q0 Q1` |
| `3` | `raw12`、`raw14`、`stride`（`shift=4`） | 32 bit LE ワードを 4 bit 右ローテートすると符号付き `I0 I1 Q0 Q1` |
| `4` | `full12` | `XOR24`（I/Q 4 サンプル分＝96 bit を 32 bit LE × 3 ワードへ可逆パック） |

## ISDB-C 復調と `mirakc` 連携（`pxs1ud-isdbc`）

`pxs1ud-isdbc` はネイティブ I/Q ポートから `raw12`（デフォルト）、`raw14`、または `full12` ストリームを受け取り、J.83 Annex C（5.274 MBd・64-QAM）復調と TSMF（JCTEA STD-007、PID `0x002F`）の指定 TS 抽出を行って 188 バイトの MPEG-2 TS を標準出力へ書き出します。

```sh
pxs1ud-isdbc --endpoint auto --channel 435:0x1234 --b25 --seconds 10 --stats > output.ts
```

- `--endpoint <host:port|/path|auto>`: 接続先（`auto` はローカル Unix ソケットを優先し、なければ `127.0.0.1:1235` を使用）
- `--b25`: 選局・復調の裏でスマートカードを初期化し、`libaribb25.so.0` を `dlopen` してプロセス内で MULTI2 復号を実行
- `--seconds <sec>`: 取得秒数の指定（ドロップ発生時や対象 TS が見つからない場合は非ゼロで終了。省略または `0` で連続受信）
- `--stats`: 終了時に CFO・MER・Reed-Solomon 訂正数・TSMF 統計を JSON で標準エラーへ出力

`mirakc` コンテナから呼び出すためのラッパースクリプト `pxs1ud-isdbc-bs` と設定例 `mirakc-bs-config.yml` も同梱しています。コンテナ側に `/run/pcscd`、I/Q 用 Unix ソケットのディレクトリ、およびホスト側の共有ライブラリ（`/opt/recisdb-host`）をマウントし、`pxs1ud-isdbc` と `pxs1ud-isdbc-bs` を配置して使います。

## ライセンス

ソースコードは [Apache-2.0](LICENSE-APACHE) または [MIT](LICENSE-MIT) のデュアルライセンスで提供します。

USB 受信ライブラリは `libusb-1.0`（LGPL-2.1-or-later）へ動的リンクし、`pxs1ud-isdbc` は `--b25` 指定時のみ `dlopen("libaribb25.so.0")` を呼び出します。各外部ライブラリにはそれぞれの配布ライセンスが適用されます。

Unless you explicitly state otherwise, any contribution intentionally submitted for inclusion in the work by you, as defined in the Apache-2.0 license, shall be dual licensed as above, without any additional terms or conditions.
