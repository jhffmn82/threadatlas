FROM python:3.13-slim
RUN useradd -m -u 1000 user
USER user
WORKDIR /home/user/wiki
ENV PATH=/home/user/.local/bin:$PATH FASTEMBED_CACHE_PATH=/home/user/models THREADS=2
RUN pip install --no-cache-dir fastembed==0.9.1 onnxruntime==1.31.1 numpy==2.5.4 jinja2==3.1.6 requests==2.34.2
COPY --chown=user . .
# The two search models are kept in the image, so a Space that wakes does not fetch them again.
RUN python -c "from shared import SMALL, embedder; from retrieval import reranker; embedder(SMALL); reranker()"
# The store is attached at /data, and is read from the machine's own disk.
CMD cp -r /data /home/user/store && python wiki.py /home/user/store /home/user/store /home/user/store/front.json "Western Mythology" --sources /home/user/store/mythology.json --host 0.0.0.0 --port 7860
