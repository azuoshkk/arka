import io
import os
import queue
import re
import threading
import wave
from collections import deque

import cv2
import numpy as np
import ollama
import sounddevice as sd
from faster_whisper import WhisperModel
from piper import PiperVoice

# ----------------------------------------------------------------------------
# Configuração
# ----------------------------------------------------------------------------
LLM_MODEL = "qwen3:1.7b"
EMBED_MODEL = "bge-m3"
KEEP_ALIVE = "30m"          # mantém os modelos na RAM entre as perguntas
LLM_TEMPERATURE = 0.2
LLM_CTX = 2048
MAX_HISTORY_MESSAGES = 6    # últimas 3 trocas (evita estourar o num_ctx)

SAMPLE_RATE = 16000
BLOCK_DURATION = 0.2
SILENCE_THRESHOLD = 0.015
SILENCE_BLOCKS = 5          # 5 * 0.2s = 1s de silêncio encerra a fala
MIN_AUDIO_SECONDS = 0.4     # ignora ruídos curtos (evita alucinação do Whisper)
MIC_NAME = "Solid_State_System"

COMANDO_LIMIAR = 80
COMANDOS = ["arka, liberar acesso", "arca, liberar acesso", "liberar acesso"]

SYSTEM_PROMPT = {
    "role": "system",
    "content": """
    Você é Arka, assistente virtual da empresa IPQ.
    Responda sempre em português brasileiro.
    Seja objetiva e profissional.
    Se não souber uma informação, admita.
    Não responda de assuntos que tangenciem muito a empresa
    """,
}


# ----------------------------------------------------------------------------
# Embeddings e base de conhecimento
# ----------------------------------------------------------------------------
def embed_texts(textos):
    """Gera embeddings já normalizados (produto escalar == similaridade cosseno)."""
    r = ollama.embed(model=EMBED_MODEL, input=textos, keep_alive=KEEP_ALIVE)
    vecs = np.asarray(r["embeddings"], dtype=np.float32)
    vecs /= np.linalg.norm(vecs, axis=1, keepdims=True) + 1e-12
    return vecs


def load_embeddings(path, textos):
    """Usa cache em .npy; só recalcula se o arquivo de texto mudou."""
    cache = f"{path}.npy"
    if os.path.exists(cache) and os.path.getmtime(cache) >= os.path.getmtime(path):
        vecs = np.load(cache)
        if len(vecs) == len(textos):
            return vecs
    vecs = embed_texts(textos)
    np.save(cache, vecs)
    return vecs


def read_file(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def load_faq(path):
    blocos = [b.strip() for b in read_file(path).split("\n\n")]
    return [b for b in blocos if b.startswith("PERGUNTA:")]


def load_lista(path):
    return [linha.strip() for linha in read_file(path).split("\n") if linha.strip()]


def extrair_resposta(bloco):
    if "RESPOSTA:" not in bloco:
        return bloco.strip()
    return bloco.split("RESPOSTA:", 1)[1].split("FONTES:", 1)[0].strip()


class Base:
    """Textos + embeddings. Busca vetorizada, sem ordenar tudo."""

    def __init__(self, path, loader):
        self.textos = loader(path)
        self.vecs = load_embeddings(path, self.textos)

    def melhor_score(self, q):
        return float((self.vecs @ q).max()) * 100

    def top_k(self, q, k=3):
        scores = self.vecs @ q
        k = min(k, len(scores))
        idx = np.argpartition(scores, -k)[-k:]
        idx = idx[np.argsort(scores[idx])[::-1]]
        return [(int(i), float(scores[i]) * 100) for i in idx]


# ----------------------------------------------------------------------------
# Roteamento
# ----------------------------------------------------------------------------
def is_command(frase, q, comandos_vecs):
    palavras = set(frase.lower().replace(",", "").split())
    if palavras & {"nao", "não"}:
        return False
    return float((comandos_vecs @ q).max()) * 100 > COMANDO_LIMIAR


def choose_route(q, ipq_base, gerais_base):
    return "IPQ" if ipq_base.melhor_score(q) > gerais_base.melhor_score(q) else "GERAL"


# ----------------------------------------------------------------------------
# Áudio: entrada (STT)
# ----------------------------------------------------------------------------
def find_mic():
    for i, d in enumerate(sd.query_devices()):
        if MIC_NAME in d["name"] and d["max_input_channels"] > 0:
            return i
    raise RuntimeError("Microfone USB não encontrado.")


def hear(model):
    """Gerador de frases. O microfone fica pausado enquanto o consumidor
    processa/fala (o yield acontece dentro do try, antes do finally)."""
    pausado = threading.Event()
    fila = queue.Queue()
    pre_buffer = deque(maxlen=2)
    audio_buffer = []
    silence_blocks = 0
    min_samples = int(SAMPLE_RATE * MIN_AUDIO_SECONDS)

    def callback(indata, frames, time, status):
        if not pausado.is_set():
            fila.put(indata.copy())

    with sd.InputStream(
        device=find_mic(),
        samplerate=SAMPLE_RATE,
        channels=1,
        dtype="float32",
        blocksize=int(SAMPLE_RATE * BLOCK_DURATION),
        callback=callback,
    ):
        print("Pode falar!")

        while True:
            block = fila.get()
            volume = np.sqrt(np.mean(block ** 2))

            if volume > SILENCE_THRESHOLD:
                if not audio_buffer:
                    audio_buffer.extend(pre_buffer)
                    pre_buffer.clear()
                audio_buffer.append(block)
                silence_blocks = 0

            elif audio_buffer:
                audio_buffer.append(block)
                silence_blocks += 1

                if silence_blocks < SILENCE_BLOCKS:
                    continue

                audio = np.concatenate(audio_buffer).flatten()
                audio_buffer.clear()
                silence_blocks = 0

                if len(audio) < min_samples:
                    continue

                pausado.set()
                try:
                    segments, _ = model.transcribe(
                        audio,
                        initial_prompt=(
                            "Esta conversa é sobre a IPQ Tecnologia. "
                            "Termos frequentes: IPQ, Arka, Arcanjo e Tático."
                        ),
                        beam_size=2,                      # 5 -> 2: bem mais rápido na CPU
                        language="pt",
                        task="transcribe",
                        vad_filter=True,
                        condition_on_previous_text=False,
                    )
                    texto = " ".join(s.text.strip() for s in segments if s.text.strip())
                    if texto:
                        yield texto
                finally:
                    while True:                           # descarta áudio acumulado
                        try:
                            fila.get_nowait()
                        except queue.Empty:
                            break
                    pre_buffer.clear()
                    pausado.clear()
            else:
                pre_buffer.append(block)


# ----------------------------------------------------------------------------
# Áudio: saída (TTS) — em memória, sem arquivo e sem ffplay
# ----------------------------------------------------------------------------
def synthesize(texto, voz):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        voz.synthesize_wav(texto, w)
    buf.seek(0)
    with wave.open(buf, "rb") as w:
        rate = w.getframerate()
        audio = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    return audio, rate


class Falante:
    """Thread que sintetiza e toca frases enquanto o LLM continua gerando."""

    def __init__(self, voz):
        self.voz = voz
        self.fila = queue.Queue()
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            texto = self.fila.get()
            try:
                audio, rate = synthesize(texto, self.voz)
                sd.play(audio, rate)
                sd.wait()
            except Exception as e:
                print(f"[TTS] erro: {e}")
            finally:
                self.fila.task_done()

    def say(self, texto):
        texto = re.sub(r"[*_#`]", "", texto).strip()
        if texto:
            self.fila.put(texto)

    def wait(self):
        self.fila.join()


# ----------------------------------------------------------------------------
# LLM (streaming: começa a falar na primeira frase)
# ----------------------------------------------------------------------------
FIM_FRASE = re.compile(r"(?<=[.!?:\n])\s+")


def stream_resposta(messages, falante, min_chars=25):
    stream = ollama.chat(
        model=LLM_MODEL,
        messages=messages,
        think=False,
        stream=True,
        keep_alive=KEEP_ALIVE,
        options={"temperature": LLM_TEMPERATURE, "num_ctx": LLM_CTX},
    )

    print("Arka: ", end="", flush=True)
    partes, buffer, pendente = [], "", ""

    for chunk in stream:
        pedaco = chunk["message"]["content"]
        print(pedaco, end="", flush=True)
        partes.append(pedaco)
        buffer += pedaco

        *frases, buffer = FIM_FRASE.split(buffer)
        for f in frases:
            pendente += " " + f
            if len(pendente) >= min_chars:   # evita falar fragmentos como "1."
                falante.say(pendente)
                pendente = ""

    falante.say(pendente + " " + buffer)
    print()
    return "".join(partes)


# ----------------------------------------------------------------------------
# Câmera
# ----------------------------------------------------------------------------
def take_photo(path="foto.jpg"):
    camera = cv2.VideoCapture(0)
    try:
        if not camera.isOpened():
            print("Câmera não pôde ser aberta.")
            return False
        for _ in range(5):                   # descarta frames de auto-exposição
            camera.read()
        ok, frame = camera.read()
        if not ok:
            print("Não foi possível capturar a imagem.")
            return False
        cv2.imwrite(path, frame)
        return True
    finally:
        camera.release()


# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------
def main():
    print("Carregando bases...")
    faq = Base("conhecimentos.txt", load_faq)
    respostas_faq = [extrair_resposta(b) for b in faq.textos]
    ipq = Base("perguntas_IPQ.txt", load_lista)
    gerais = Base("Perguntas_gerais.txt", load_lista)
    comandos_vecs = embed_texts(COMANDOS)

    print("Carregando STT...")
    stt = WhisperModel("small", device="cpu", compute_type="int8")

    print("Carregando TTS...")
    falante = Falante(PiperVoice.load("modelos/dii/dii_pt-BR.onnx"))

    historico = []

    for frase in hear(stt):
        frase = frase.strip()
        if not frase:
            continue
        print(f"\nVocê: {frase}")

        q = embed_texts([frase])[0]          # UM único embed por frase

        if is_command(frase, q, comandos_vecs):
            take_photo()
            continue

        if choose_route(q, ipq, gerais) == "IPQ":
            top3 = faq.top_k(q, 3)
            print("TOP-3 RECUPERADO:")
            for i, score in top3:
                print(f"{faq.textos[i].splitlines()[0]} | {score:.2f}")

            contexto = "\n\n".join(respostas_faq[i] for i, _ in top3)
            mensagem_atual = (
                "Responda usando apenas as informações fornecidas. "
                "Se não souber, admita.\n\n"
                f"Contexto:\n{contexto}\n\n"
                f"Pergunta:\n{frase}"
            )
        else:
            mensagem_atual = frase

        messages = [SYSTEM_PROMPT] + historico + [
            {"role": "user", "content": mensagem_atual}
        ]

        resposta = stream_resposta(messages, falante)
        falante.wait()                       # só volta a ouvir quando terminar de falar

        historico += [
            {"role": "user", "content": frase},
            {"role": "assistant", "content": resposta},
        ]
        historico = historico[-MAX_HISTORY_MESSAGES:]


if __name__ == "__main__":
    main()