"""
Motor alternativo de Visão Computacional baseado em ResNet-50 (ONNX) e Similaridade de Embeddings.
Implementa:
- Pré-processamento padrão ImageNet (224x224, RGB, normalização por média/desvio padrão).
- Extração de embeddings via ONNX Runtime (modelo ResNet-50).
- Busca por similaridade de cosseno contra o índice pré-computado das PANCs cadastradas.
- Retorno compatível com services/ia_service.py (RF05, RF14, RNF01, RNF07).
"""

import math
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import onnxruntime as ort
from PIL import Image
from sqlalchemy.orm import Session

from models.planta import Planta
from services.ia_service import (
    AVISO_BAIXA_CONFIANCA,
    AVISO_SEGURANCA_OBRIGATORIO,
    LIMIAR_BAIXA_CONFIANCA,
    avaliar_confianca,
)

ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_MODEL_PATH = ROOT_DIR / "data" / "models" / "resnet50_embeddings.onnx"
DEFAULT_EMBEDDINGS_PATH = ROOT_DIR / "data" / "plantas_embeddings_resnet50.npz"

IMAGENET_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
IMAGENET_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)

_session_cache: Dict[str, ort.InferenceSession] = {}
_embeddings_cache: Dict[str, Tuple[np.ndarray, np.ndarray]] = {}


def limpar_cache_onnx() -> None:
    """Limpa caches em memória de sessão ONNX e embeddings (útil em testes ou reindexação)."""
    _session_cache.clear()
    _embeddings_cache.clear()


def normalizar_l2(vetor: np.ndarray) -> np.ndarray:
    """Normaliza um vetor 1D ou matriz 2D (por linha) para norma L2 unitária."""
    arr = np.asarray(vetor, dtype=np.float32)
    if arr.ndim == 1:
        norma = float(np.linalg.norm(arr))
        return arr / max(norma, 1e-12)
    normas = np.linalg.norm(arr, axis=1, keepdims=True)
    return arr / np.maximum(normas, 1e-12)


def preprocessar_imagem_resnet50(caminho_imagem: Path) -> np.ndarray:
    """
    Prepara a imagem para inferência ResNet-50:
    1. Converte para RGB.
    2. Redimensiona mantendo proporção (menor lado = 256) e aplica center crop 224x224.
    3. Normaliza com média e desvio padrão do ImageNet em formato NCHW float32.
    """
    with Image.open(caminho_imagem) as img:
        img_rgb = img.convert("RGB")
        largura, altura = img_rgb.size
        menor_lado = min(largura, altura)
        if menor_lado > 0:
            escala = 256.0 / menor_lado
            nova_largura = max(224, int(round(largura * escala)))
            nova_altura = max(224, int(round(altura * escala)))
            img_rgb = img_rgb.resize((nova_largura, nova_altura), Image.Resampling.BILINEAR)

        w, h = img_rgb.size
        left = max(0, (w - 224) // 2)
        top = max(0, (h - 224) // 2)
        img_crop = img_rgb.crop((left, top, left + 224, top + 224))

        arr = np.asarray(img_crop, dtype=np.float32) / 255.0
        arr = (arr - IMAGENET_MEAN) / IMAGENET_STD
        arr = np.transpose(arr, (2, 0, 1))  # HWC -> CHW
        return np.expand_dims(arr, axis=0).astype(np.float32)


def _obter_sessao_onnx(model_path: Path) -> ort.InferenceSession:
    """Carrega e mantém em cache a sessão ONNX Runtime do modelo ResNet-50."""
    chave = str(model_path.resolve())
    if chave not in _session_cache:
        if not model_path.exists():
            raise FileNotFoundError(
                f"Modelo ResNet-50 ONNX não encontrado em '{model_path}'. "
                "Execute 'python scripts/gerar_embeddings_onnx.py' para baixar o modelo e gerar o índice."
            )
        _session_cache[chave] = ort.InferenceSession(
            str(model_path),
            providers=["CPUExecutionProvider"],
        )
    return _session_cache[chave]


def _carregar_embeddings_indexados(embeddings_path: Path) -> Tuple[np.ndarray, np.ndarray]:
    """Carrega do disco (com cache em memória) os IDs e embeddings L2-normalizados das plantas."""
    chave = str(embeddings_path.resolve())
    if chave not in _embeddings_cache:
        if not embeddings_path.exists():
            raise FileNotFoundError(
                f"Índice de embeddings não encontrado em '{embeddings_path}'. "
                "Execute 'python scripts/gerar_embeddings_onnx.py' antes de usar o motor ONNX."
            )
        with np.load(embeddings_path) as dados:
            ids_plantas = np.asarray(dados["ids_plantas"], dtype=np.int64)
            embeddings = normalizar_l2(np.asarray(dados["embeddings"], dtype=np.float32))
        if len(ids_plantas) == 0 or embeddings.ndim != 2:
            raise ValueError("Arquivo de embeddings vazio ou em formato inválido.")
        _embeddings_cache[chave] = (ids_plantas, embeddings)
    return _embeddings_cache[chave]


def extrair_embedding_resnet50(
    caminho_imagem: Path,
    model_path: Optional[Path] = None,
) -> np.ndarray:
    """Extrai o vetor de embedding L2-normalizado de uma imagem usando ResNet-50 ONNX."""
    caminho_modelo = model_path or Path(os.getenv("RESNET50_ONNX_MODEL_PATH", str(DEFAULT_MODEL_PATH)))
    sessao = _obter_sessao_onnx(caminho_modelo)
    input_name = sessao.get_inputs()[0].name
    tensor_entrada = preprocessar_imagem_resnet50(caminho_imagem)
    saidas = sessao.run(None, {input_name: tensor_entrada})
    vetor_bruto = np.asarray(saidas[0], dtype=np.float32).reshape(-1)
    return normalizar_l2(vetor_bruto)


def _similaridade_para_confianca(similaridade: float) -> float:
    """
    Converte similaridade de cosseno [-1, 1] para percentual de confiança [5.0, 99.0].
    Similaridades abaixo de ~0.60 ficam abaixo do limiar RNF07 (60%).
    """
    confianca = ((float(similaridade) - 0.30) / 0.50) * 100.0
    return round(max(5.0, min(99.0, confianca)), 1)


def identificar_planta_onnx(
    caminho_imagem: Path,
    db: Session,
    nome_original_arquivo: str = "",
    model_path: Optional[Path] = None,
    embeddings_path: Optional[Path] = None,
) -> Tuple[Planta, float, List[Dict[str, Any]]]:
    """
    Identifica a planta mais provável comparando o embedding ResNet-50 da foto
    com os embeddings pré-computados das plantas cadastradas no catálogo.
    """
    del nome_original_arquivo  # Identificação puramente visual por embedding

    todas_plantas = db.query(Planta).all()
    if not todas_plantas:
        raise ValueError("Catálogo de plantas vazio no banco de dados.")

    plantas_por_id = {p.id_planta: p for p in todas_plantas}

    caminho_indice = embeddings_path or Path(
        os.getenv("RESNET50_EMBEDDINGS_PATH", str(DEFAULT_EMBEDDINGS_PATH))
    )
    ids_indexados, matriz_embeddings = _carregar_embeddings_indexados(caminho_indice)

    # Filtra apenas plantas presentes no banco atual
    indices_validos = [i for i, pid in enumerate(ids_indexados) if int(pid) in plantas_por_id]
    if not indices_validos:
        raise ValueError("Nenhuma planta do banco de dados possui embedding indexado.")

    ids_validos = ids_indexados[indices_validos]
    matriz_valida = matriz_embeddings[indices_validos]

    embedding_query = extrair_embedding_resnet50(caminho_imagem, model_path=model_path)
    if embedding_query.shape[0] != matriz_valida.shape[1]:
        raise ValueError(
            f"Dimensão do embedding extraído ({embedding_query.shape[0]}) difere do índice ({matriz_valida.shape[1]})."
        )

    similaridades = matriz_valida @ embedding_query
    ordem_desc = np.argsort(similaridades)[::-1]
    top_indices = ordem_desc[:4]

    top_sims = [float(similaridades[idx]) for idx in top_indices]
    top_plantas = [plantas_por_id[int(ids_validos[idx])] for idx in top_indices]

    # Softmax com temperatura sobre os top-k para distribuir probabilidades relativas das alternativas
    temperatura = 0.1
    max_sim = top_sims[0]
    exps = [math.exp((s - max_sim) / temperatura) for s in top_sims]
    soma_exps = sum(exps)
    probs = [e / soma_exps for e in exps]

    planta_vencedora = top_plantas[0]
    confianca_percentual = _similaridade_para_confianca(top_sims[0])

    outras_possibilidades: List[Dict[str, Any]] = []
    for i in range(1, len(top_plantas)):
        alt_planta = top_plantas[i]
        outras_possibilidades.append({
            "id_planta": alt_planta.id_planta,
            "nome_popular": alt_planta.nome_popular,
            "nome_cientifico": alt_planta.nome_cientifico,
            "confianca": round(probs[i] * 100.0, 1),
        })

    return planta_vencedora, confianca_percentual, outras_possibilidades


__all__ = [
    "AVISO_SEGURANCA_OBRIGATORIO",
    "AVISO_BAIXA_CONFIANCA",
    "LIMIAR_BAIXA_CONFIANCA",
    "avaliar_confianca",
    "extrair_embedding_resnet50",
    "identificar_planta_onnx",
    "limpar_cache_onnx",
    "normalizar_l2",
    "preprocessar_imagem_resnet50",
]
