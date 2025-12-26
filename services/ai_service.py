import torch
from transformers import AutoProcessor, Qwen2_5_VLForConditionalGeneration
from PIL import Image
import os
import re
from typing import List, Tuple

# 条件导入可选依赖
try:
    import PyPDF2
except ImportError:
    PyPDF2 = None

try:
    from docx import Document  # python-docx 的正确导入方式
except ImportError:
    Document = None

# 尝试导入sentence-transformers用于语义检索，如果没有则使用简单的关键词匹配
try:
    from sentence_transformers import SentenceTransformer
    import numpy as np
    _embedding_model = None
except ImportError:
    SentenceTransformer = None
    np = None

# 全局单例：避免重复加载模型与处理器
_global_model = None
_global_processor = None

def get_qwen25vl_model():
    """获取 Qwen2.5-VL-3B-Instruct 模型与处理器（单例）"""
    global _global_model, _global_processor

    if _global_model is None or _global_processor is None:
        print("正在加载 Qwen2.5-VL-3B-Instruct 模型...")
        
        # 优先使用本地models目录，其次使用环境变量，最后使用HF缓存
        script_dir = os.path.dirname(os.path.dirname(__file__))
        local_model_dir = os.path.join(script_dir, "models", "Qwen2.5-VL-3B-Instruct")
        
        if os.path.isdir(local_model_dir) and os.path.exists(os.path.join(local_model_dir, "config.json")):
            model_id = local_model_dir
            print(f"使用本地模型: {model_id}")
        else:
            model_id = os.environ.get('QWEN_VL_MODEL_PATH', 'Qwen/Qwen2.5-VL-3B-Instruct')
            if model_id == 'Qwen/Qwen2.5-VL-3B-Instruct':
                print(f"使用HF模型ID（将从缓存加载）: {model_id}")
            else:
                print(f"使用环境变量指定的模型: {model_id}")

        # 处理器包含分词器与图像预处理
        _global_processor = AutoProcessor.from_pretrained(model_id)

        # 使用 float16 + FlashAttention，自动设备映射（减少显存压力，避免强制全量上显存）
        print("使用 float16 + FlashAttention 加载模型（auto 设备映射）...")
        _global_model = Qwen2_5_VLForConditionalGeneration.from_pretrained(
            model_id,
            torch_dtype=torch.float16,
            attn_implementation="flash_attention_2",
            device_map="auto",  # 允许自动切分，减少显存爆掉风险
            low_cpu_mem_usage=True,
            trust_remote_code=True,  # 信任远程代码，确保模型正确加载
        )
        print("Qwen2.5-VL-3B-Instruct 模型加载完成（float16 + FlashAttention，auto设备映射）。")

    return _global_processor, _global_model


def get_embedding_model():
    """获取文本嵌入模型（用于语义检索）"""
    global _embedding_model
    if SentenceTransformer is None:
        return None
    if _embedding_model is None:
        try:
            # 使用中文优化的embedding模型
            _embedding_model = SentenceTransformer('paraphrase-multilingual-MiniLM-L12-v2')
            print("文本嵌入模型加载完成")
        except Exception as e:
            print(f"嵌入模型加载失败: {e}")
            return None
    return _embedding_model


def split_text_into_chunks(text: str, chunk_size: int = 500, overlap: int = 50) -> List[str]:
    """将长文本分割成重叠的片段
    
    Args:
        text: 输入文本
        chunk_size: 每个片段的字符数
        overlap: 片段之间的重叠字符数
    
    Returns:
        文本片段列表
    """
    if len(text) <= chunk_size:
        return [text]
    
    chunks = []
    start = 0
    while start < len(text):
        end = start + chunk_size
        chunk = text[start:end]
        
        # 尝试在句子边界处截断
        if end < len(text):
            # 查找最后一个句子结束符
            last_period = max(
                chunk.rfind('。'),
                chunk.rfind('！'),
                chunk.rfind('？'),
                chunk.rfind('\n'),
                chunk.rfind('.')
            )
            if last_period > chunk_size * 0.5:  # 如果找到的位置不是太靠前
                chunk = chunk[:last_period + 1]
                end = start + last_period + 1
        
        chunks.append(chunk.strip())
        start = end - overlap  # 保持重叠
    
    return chunks


def retrieve_relevant_chunks(question: str, chunks: List[str], top_k: int = 3) -> List[Tuple[str, float]]:
    """检索与问题最相关的文本片段
    
    Args:
        question: 用户问题
        chunks: 文本片段列表
        top_k: 返回top k个最相关片段
    
    Returns:
        (片段, 相似度分数) 的列表，按相似度降序排列
    """
    embedding_model = get_embedding_model()
    
    if embedding_model and np:
        # 使用语义嵌入检索
        try:
            question_embedding = embedding_model.encode(question, convert_to_numpy=True)
            chunk_embeddings = embedding_model.encode(chunks, convert_to_numpy=True)
            
            # 计算余弦相似度
            similarities = np.dot(chunk_embeddings, question_embedding) / (
                np.linalg.norm(chunk_embeddings, axis=1) * np.linalg.norm(question_embedding)
            )
            
            # 获取top k
            top_indices = np.argsort(similarities)[-top_k:][::-1]
            return [(chunks[i], float(similarities[i])) for i in top_indices]
        except Exception as e:
            print(f"语义检索失败，使用关键词匹配: {e}")
    
    # 回退到简单的关键词匹配
    question_keywords = set(re.findall(r'[\u4e00-\u9fff]+|\w+', question.lower()))
    
    scores = []
    for chunk in chunks:
        chunk_keywords = set(re.findall(r'[\u4e00-\u9fff]+|\w+', chunk.lower()))
        # 计算关键词重叠度
        overlap = len(question_keywords & chunk_keywords)
        score = overlap / max(len(question_keywords), 1)
        scores.append(score)
    
    # 获取top k
    top_indices = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)[:top_k]
    return [(chunks[i], scores[i]) for i in top_indices]


def extract_text_from_file(file_path):
    """从文件中提取文本内容"""
    ext = os.path.splitext(file_path)[1].lower()
    
    try:
        if ext == '.pdf':
            if not PyPDF2:
                return "需要安装 PyPDF2: pip install PyPDF2"
            # 提取PDF文本
            text = ""
            with open(file_path, 'rb') as f:
                reader = PyPDF2.PdfReader(f)
                for page in reader.pages:
                    text += page.extract_text() + "\n"
            return text.strip()
        
        elif ext in ['.doc', '.docx']:
            if not Document:
                return "需要安装 python-docx: pip install python-docx"
            # 提取Word文档文本
            doc = Document(file_path)
            text = "\n".join([para.text for para in doc.paragraphs])
            return text.strip()
        
        elif ext == '.txt':
            # 读取文本文件
            with open(file_path, 'r', encoding='utf-8') as f:
                return f.read().strip()
        
        else:
            return f"不支持的文件格式: {ext}"
    
    except Exception as e:
        return f"文件读取失败: {str(e)}"


def ask_document_question(file_path, question):
    """基于文档内容回答问题（使用RAG方法）"""
    processor, model = get_qwen25vl_model()
    
    ext = os.path.splitext(file_path)[1].lower()
    
    # 只支持PDF和Word文档
    if ext not in ['.pdf', '.doc', '.docx']:
        return "AI问答功能仅支持PDF和Word文档格式"
    
    # 提取文档文本
    document_text = extract_text_from_file(file_path)
    
    if document_text is None or "不支持" in document_text or "失败" in document_text:
        return document_text or "无法读取文档内容"
    
    # 如果文档较短，直接使用全文
    if len(document_text) <= 2000:
        context = document_text
        print(f"[INFO] 文档较短({len(document_text)}字符)，使用全文回答")
    else:
        # 文档较长，使用RAG方法
        print(f"[INFO] 文档较长({len(document_text)}字符)，使用检索增强生成(RAG)")
        
        # 1. 分割文档
        chunks = split_text_into_chunks(document_text, chunk_size=500, overlap=50)
        print(f"[INFO] 文档已分割为 {len(chunks)} 个片段")
        
        # 2. 检索相关片段
        relevant_chunks = retrieve_relevant_chunks(question, chunks, top_k=3)
        print(f"[INFO] 检索到 {len(relevant_chunks)} 个相关片段")
        
        # 3. 构建上下文
        context_parts = []
        for i, (chunk, score) in enumerate(relevant_chunks, 1):
            context_parts.append(f"[片段{i}] (相关度: {score:.2f})\n{chunk}")
            print(f"[DEBUG] 片段{i}相关度: {score:.2f}, 长度: {len(chunk)}字符")
        
        context = "\n\n".join(context_parts)
        
        # 确保总长度不超过限制
        if len(context) > 3000:
            context = context[:3000] + "..."
    
    # 构建提示词
    prompt = f"""你是煤矿标准知识的专家。请基于以下文档片段回答问题。

文档内容：
{context}

用户问题：{question}

请给出准确、简洁的回答。如果文档中没有相关信息，请说明并加入自己的理解。"""
    
    try:
        # 构建对话消息
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt}
                ]
            }
        ]
        
        # 准备输入
        text_prompt = processor.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
        inputs = processor(
            text=[text_prompt],
            return_tensors="pt"
        ).to(model.device)
        
        # 生成回答
        with torch.no_grad():
            output_ids = model.generate(
                **inputs,
                max_new_tokens=512,
                do_sample=False
            )
        
        # 解码回答（只返回新生成的部分）
        generated_ids = [
            output_ids[len(input_ids):]
            for input_ids, output_ids in zip(inputs.input_ids, output_ids)
        ]
        answer = processor.batch_decode(
            generated_ids,
            skip_special_tokens=True,
            clean_up_tokenization_spaces=True
        )[0]
        
        return answer
    
    except Exception as e:
        return f"AI处理失败: {str(e)}"
