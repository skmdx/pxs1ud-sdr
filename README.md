# pxs1ud-sdr

PLEX PX-S1UD（USB ID `3275:0080`、Siano SMS2270 RIO）で広帯域 I/Q キャプチャ・ネットワーク配信を行うツールと、J.83 Annex C（ISDB-C）64-QAM 復調器の実装です。

リポジトリには純正ファームウェアやビルド済みバイナリを含めていません。ビルド時にソースからアセンブルした RAM パッチ（`ISDB-IQ20`）を、実行環境の `/lib/firmware/isdbt_rio.inp`（`SMS-ISDBT 07.03.09 RIO`）へメモリ上で合成してチューナの SRAM にロードします。選局時に指定できる中心周波数は **32.05–1,255.5 MHz** です。広帯域アンテナで基本波受信を確認した最低周波数は 76.5 MHz（FM 放送）、最高周波数は 1,090 MHz（航空機の Mode S）でした。局発の高調波を利用した試験では、2,402 MHz と 2,426 MHz の Bluetooth LE 広告を繰り返し受信して復元できました。[受信を確認した周波数と測定条件](docs/hardware-limits.md#5-rf-フロントエンド周波数範囲ゲインif-特性)

## プロファイル一覧

| プロファイル | 公称サンプルレート | ビット幅 | USB 転送レート | 主な用途 |
|---|---:|---:|---:|---|
| `raw19` | 19.4667 Msps（58,400,000/3 Hz） | 8 bit | 38.93 MB/s | 高レート取得。取得中はバス 255 MHz、サンプル側 292 MHz。USB 混雑時や保存の遅延時は途中で停止する場合あり |
| `raw16` | 16.2667 Msps（48,800,000/3 Hz） | 8 bit | 32.53 MB/s | 取得中はバス 212 MHz、サンプル側 244 MHz |
| `raw14` | 14.8 Msps | 8 bit | 29.6 MB/s | 通常のバスクロックでの広帯域観測。取得中はサンプル側 222 MHz |
| `full12` | 12.0 Msps | 12 bit | 36.0 MB/s | ADC 12 bit の可逆パック取得（`XOR24` 形式、`stream` 出力時は 16 bit 展開で 48 MB/s） |
| `raw12` | 12.0 Msps | 8 bit | 24.0 MB/s | ストリーミング配信・1 チャンネル復調のデフォルト |
| `fir4` | 6.0 Msps | 8 bit | 12.0 MB/s | チューナ側の 4 タップ対称 FIR フィルタによる 1/2 間引き |
| `stride` | 12.0 Msps ÷ 間引き比 | 8 bit | 6.0–24.0 MB/s | `capture` コマンドのデフォルト（間引き比 `1–4`、ビットシフト `0–4`） |

12 Msps 系プロファイル（`raw12` / `full12` / `fir4` / `stride`）では、純正ファームウェアのスプリアス回避によって選局時にサンプルクロックが変動することがあるため、記録メタデータおよび配信ヘッダには選局後の実効サンプルレートを出力します。SoC・RF・USB・メモリマップ・レジスタ一覧を含む全体仕様は [docs/hardware-spec.md](docs/hardware-spec.md)、I/Q 連続取得の限界（クロック構成・USB 2.0 実効帯域・ARC700 処理時間・RF/IF 特性・ゲイン制御の詳細実測）は [docs/hardware-limits.md](docs/hardware-limits.md) を参照してください。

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
pxs1ud-iq capture 435000000 iq_out --profile raw16 --seconds 5
pxs1ud-iq capture 493250000 iq19_out --profile raw19 --seconds 5
pxs1ud-iq decode iq_out iq_out.npz

# インターリーブ形式の符号付き I/Q（full12 は int16 LE、それ以外は int8）を標準出力へ出力
pxs1ud-iq stream 435000000 --profile raw12 > stream.iq

# VHF 局発の奇数次高調波混合を RF 基準の SigMF（cf32_le、公称 3 Msps）で記録
pxs1ud-iq harmonic 335000000 iq335-h3 --seconds 2
```

- **取得長**: `--seconds`（秒指定、1 バンク単位で切り上げ、最大 340 秒）または `--banks`（DMA バンク数）で指定します。`stream` で長さを省略すると `Ctrl-C` で止めるまで出力し続けます。
- **取得中のゲイン固定**　`capture`、`stream`、`harmonic`、`pxs1ud-scan` は `--lna 1..5`、`--mixer 1..7`、`--pga 6..89` を独立に指定できます。`--lna` は 356 MHz 未満で UHF LNA から VHF ミキサへの結合、356 MHz 以上で UHF LNA の段を選びます。各項目は省略または `0` で自動です。VHF の結合は選局時に高感度の `0x3f` を既定として純正 AGC を追従させ、強電界や CATV 環境では `--lna 1..4` で減衰できます。手動指定したフィールドは取得終了時に復元します。
- **アナログ帯域幅**　同じコマンドの `--lpf 1..11` で取得中のベースバンド LPF を選べます。`1..7` は広帯域 LPF（`raw16` での −3 dB 全幅はコード順に 1.8、3.4、5.0、7.2、10.0、10.8、11.4 MHz）、`8..11` は単局受信向けの狭帯域アナログ LPF（`full12` 実測の −3 dB 全幅は順に 282、346、392、486 kHz、±1 MHz で −36〜−43 dB 減衰）です。`8..11` の自動ゲイン時は取得前に LPF を事前適用して純正 AGC を狭帯域信号へ追従させてから DMA を開始し、終了時に広帯域設定へ復元します。省略または `0` で純正設定を使います。
- **高調波受信（`harmonic`）**: VHF 局発の 3 次・5 次混合（`--order 3|5`、`--if-hz` でオフセット調整可）で得た I/Q の周波数軸を補正して SigMF 形式で保存し、`core:sample_rate` に選局後の実効サンプルレートを記録します。
- **`capture.json`**: `rate_num / rate_den` には選局後の実効サンプルレートが保存されます。

## ネットワーク配信とスペクトラムアナライザ

### `pxs1ud-rtl-tcp`

標準の `rtl_tcp` クライアント（SDR++、GQRX など、デフォルト `:1234`）とネイティブ I/Q クライアント（デフォルト `:1235`、`--iq-unix PATH` で Unix ドメインソケットも併用可）向けに待ち受けます。最後に受け付けた接続が受信機を使います。SDR を接続すると進行中の ISDB-C 録画はその時点で中断し、逆に `pxs1ud-isdbc` を起動すると使用中の SDR 接続が切れます。サーバーは先の受信処理を停止し、USB 転送の後処理を終えてから次の接続に渡します。起動時に現行パッチが未適用であれば自動でロードします（ファームウェアのパス指定は `--stock FILE`）。

```sh
pxs1ud-rtl-tcp --host 127.0.0.1 --rtl-tcp-port 1234 --iq-port 1235 --iq-unix /run/user/1000/pxs1ud-iq.sock
```

- **`rtl_tcp` ポート**: 符号なし 8 bit のインターリーブ I/Q を出力します。要求サンプルレートは最寄りの対応値（`1 / 1.2 / 1.5 / 2 / 2.4 / 3 / 6 / 12 / 14.8 / 16.2667 / 19.4667 Msps`）に丸められます。手動ゲインモードでは相対 dB またはゲインインデックスで PGA（`6..89`）を調整でき、PGA の自動モードにも戻せます。サーバーの `--lna 1..5`、`--mixer 1..7`、`--lpf 1..11` はこのポートの全取得に適用され、ネイティブポートではリクエストごとに `lna`、`mixer`、`lpf` を指定します。

### `pxs1ud-specan`

ブラウザで波形を確認できるリアルタイム PSD・ウォーターフォール・広帯域スイープ対応のスペクトラムアナライザです（デフォルト `http://127.0.0.1:8074/`）。待受けアドレス・ポートは `--host`（複数指定可）・`--port` で変更でき、`--receiver` には `host:port` または Unix ドメインソケットを指定できます。別マシンの `pxs1ud-rtl-tcp` にも SSH ポートフォワード経由で接続できます。

```sh
ssh -NT -o ExitOnForwardFailure=yes -L 1235:127.0.0.1:1235 "$receiver_host"
pxs1ud-specan --receiver 127.0.0.1:1235
```

主な機能:

- **リアルタイム表示**: 全 5 プロファイルと `1–3 Msps` の狭帯域 FIR 表示、詳細設定の RF LNA 欄（`1..5`）、Mixer 欄（`1..7`）、PGA 欄（`6..89`）によるゲイン固定と LPF メニューによるアナログ帯域幅選択（広帯域 `1.8–11.4 MHz`・単局狭帯域 `280–490 kHz`、`自動` のまま狭帯域 FIR や `fir4` を選ぶと表示帯域幅に合う LPF へ自動追従）、ワンタップで狭帯域アナログ LPF と最適 IF オフセット（WFM +100 kHz / AM・NFM +80 kHz）を切り替える `単局狭帯域` ボタン、一過性オーバーラン・切断時の自動再接続復帰。
- **解析・表示操作**: 広帯域スイープ、Max/Min Hold、2 点マーカ（周波数・レベル差）、`1×–64×` ズーム／パン、実測値に基づく IF 帯域補正、実効サンプルレートに基づく周波数軸計算（90 MHz 倍数付近のクロックシフト帯では `raw14` へ自動切替）。
- **クリーン表示・エントロピースキャン**: リアルタイム時の DC・無変調スプリアス除去、広帯域スイープ時のデュアル LO 最小包絡線＋実波一覧、マルチ秒 STFT による時間エントロピー $Z_t$（σ）可視化（内蔵クロック・SSC コーム・水晶高調波の自動除外、検出波からワンタップ復調移動）。
- **ブラウザ音声復調**: WFM / NFM / 同期 AM（±2.5 kHz キャリア自動追尾・適応型 USB/LSB 側波帯合成・既定 6 kHz / 300–3,000 Hz 音声フィルタ） / USB / LSB、48 kHz Web Audio 再生、SMS2270 整数 N（Integer-N）PLL 格子＋内蔵 3 次クロック衝突帯回避＋`BQR1` 4 点自動最適 LO 選択（`最適LO` ボタン・局プリセット連動）・スケルチ対応。

### `pxs1ud-scan`

ネイティブ I/Q ポート（`--receiver`、デフォルト `127.0.0.1:1235`）を用いて指定帯域をデュアル LO オーバーラップで掃引し、偽像・スプリアス・高調波を除外して実波のみを一覧出力する CLI です。

```sh
pxs1ud-scan 76M 108M
pxs1ud-scan 380M 476M --show-rejected
pxs1ud-scan 40M 960M --json scan.json
# 数秒間 STFT ＋時間エントロピーで微弱変調波・間欠バーストを探索
pxs1ud-scan 118M 137M --entropy --dwell 3.0
pxs1ud-scan --entropy --pga 18 --dwell 5 398M 400M
```

- **高速選局**　PGA を手動固定したスイープは、同一バンド・同一 VCO 校正区間内で RF 専用リチューンを使います。自動 PGA では通常選局で AGC の整定を待ちます。`pxs1ud-scan --fast-tune` で自動 PGA でも高速選局を試せます。区間を越える場合や PLL がロックしない場合は通常選局に戻ります。
- **通常スキャン**: 全周波数を異なる 2 つ以上の LO から観測して最小包絡線をとることで LO 依存ゴースト（I/Q イメージ・3 次高調波折り返し等）を除去し、さらに狭帯域集中度・時間変動による無変調 CW／クロック系スプリアス判定、および帯域内外プローブ（`f/2`・`f/3`）による高調波判定を行います。
- **エントロピースキャン（`--entropy`）**: 各 LO で数秒間連続受信（既定 `--dwell 3.0`、`FFT=8192`）し、下位パーセンタイル正規化による時間方向シャノンエントロピー $H_t(f)$ の低下量（`--z-threshold`、既定 `5.0σ`）と複数 IF 照合で、平均 SNR 0 dB 前後の微弱変調波や間欠バーストを抽出します。内蔵クロック・SSC コーム・水晶高調波を自動除外し、広帯域／セルラー断片を結合します。
- **プロファイル自動選択とゲイン**: `--profile auto`（既定）は通常スキャン時に `raw12` を基本としつつ 90 MHz 倍数付近のクロックシフト帯のみ `raw14` へ切り替え、`--entropy` 時は `raw14` を既定とします。周波数計算は実効サンプルレートに追従し、通常スキャンと `--entropy` の両方で `--lna`、`--mixer`、`--pga`、`--lpf` を指定できます。

### ネイティブ I/Q プロトコルとデータ形式

ネイティブポート（デフォルト `:1235` または `--iq-unix`）は 1 行 1 JSON でやり取りします。受信機を引き継ぐと `ready` が返ります。次の接続に引き継がれた側は `cause` が `preempted` の `error` を受け取って終了します。

- **リクエスト**: `op` に `stream`（`hz`）、`sweep`（`start_hz`, `stop_hz`, `step_hz`, `banks`）、または `stop`（接続維持のまま現行取得を停止）を指定します。共通項目は `profile`, `decim`, `shift`, `ppm`, `pga`, `lna`, `mixer`, `lpf`, `fast_tune`, `id` です。`lna` は整数 `0..5`、`mixer` は整数 `0..7`、`lpf` は整数 `0..11`（各項目の省略時は `0`）で、`start` がゲインと LPF の指定値を返します。`fast_tune: true` で単発取得や自動 PGA でも高速選局を要求できます。
- **レスポンス**: `start`（`rate_num / rate_den` に公称レート、`effective_rate_num / effective_rate_den` に選局後の実効レート）、直後に `n` バイトの生データが続く `data`、取得バンク数と終了コードを持つ `terminal`、最後に `end` が返ります（スイープ中のロック失敗時は `skip`、エラー時は `error`）。

| `format` | 対象プロファイル | データ形式 |
|---:|---|---|
| `0` | `stride`（`shift` 0–3） | 符号付き 8 bit `I0 Q0 I1 Q1` |
| `1` | `fir4` | オフセットバイナリ 8 bit `I0 I1 Q0 Q1` |
| `2` | 旧版互換（`ISDB-IQ3` 録画復号用） | 符号付き 8 bit `I0 I1 Q0 Q1` |
| `3` | `raw12`、`raw14`、`raw16`、`raw19`、`stride`（`shift=4`） | 32 bit LE ワードを 4 bit 右ローテートすると符号付き `I0 I1 Q0 Q1` |
| `4` | `full12` | `XOR24`（I/Q 4 サンプル分＝96 bit を 32 bit LE × 3 ワードへ可逆パック） |

## ISDB-C 復調と `mirakc` 連携（`pxs1ud-isdbc`）

`pxs1ud-isdbc` はネイティブ I/Q ポートから `raw12`（デフォルト）、`raw14`、`raw16`、`raw19`、または `full12` ストリームを受け取り、J.83 Annex C（5.274 MBd・64-QAM）復調と TSMF（JCTEA STD-007、PID `0x002F`）の指定 TS 抽出を行って 188 バイトの MPEG-2 TS を標準出力へ書き出します。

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
