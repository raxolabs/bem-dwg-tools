# --- Étape 1 : compilation du convertisseur DWG -> DXF (LibreDWG, commit figé)
FROM python:3.12-slim AS build
RUN apt-get update && apt-get install -y --no-install-recommends build-essential cmake git ca-certificates \
 && rm -rf /var/lib/apt/lists/*
# Commit testé le 18/11/2026 : lit correctement les DWG AutoCAD 2018 (la 0.13.3 perdait ~70 % du dessin)
ARG LIBREDWG_COMMIT=3d439037f2d31edca68267dd22e8428637e12220
RUN git init /src && cd /src && git remote add origin https://github.com/LibreDWG/libredwg \
 && git fetch --depth 1 origin $LIBREDWG_COMMIT && git checkout FETCH_HEAD \
 && git submodule update --init --depth 1 \
 && mkdir build && cd build && cmake .. -DCMAKE_BUILD_TYPE=Release -DDISABLE_WERROR=ON && make -j"$(nproc)" dwg2dxf

# --- Étape 2 : service
FROM python:3.12-slim
COPY --from=build /src/build/dwg2dxf /usr/local/bin/dwg2dxf
COPY --from=build /src/build/libredwg.so /usr/local/lib/libredwg.so
RUN ldconfig && pip install --no-cache-dir ezdxf==1.4.5 openpyxl==3.1.5 pymupdf==1.24.10
COPY compter_menuiseries.py /compter_menuiseries.py
COPY dce.py /dce.py
COPY lien.py /lien.py
COPY app.py /app.py
WORKDIR /
CMD ["python", "-u", "/app.py"]
