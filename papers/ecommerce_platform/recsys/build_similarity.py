"""Deprecated entrypoint — kept so existing cron jobs / docs keep working.

The recommendation engine was redesigned from item-to-item cosine collaborative
filtering to a LightGCN graph neural network (see ``build_recommendations.py``
and ``lightgcn.py``). This shim simply forwards to the new pipeline.
"""
from build_recommendations import main

if __name__ == "__main__":
    print("[deprecated] build_similarity.py → running LightGCN pipeline "
          "(build_recommendations.py).")
    main()
