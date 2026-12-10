#!/bin/sh
set -eu
marker=/home/node/.n8n/.studyquiz-workflow
if [ ! -f "$marker" ]; then
    n8n import:workflow --input=/workflows/studyquiz.json
    n8n publish:workflow --id=StudyQuizFlow001
    touch "$marker"
fi
exec n8n start
