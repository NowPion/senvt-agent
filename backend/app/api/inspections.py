from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_container, get_session
from app.operations.inspections.schemas import InspectionReport, RunSummary, StartInspection
from app.operations.inspections.service import InspectionBusy, execute_report, get_report, list_reports, start_report
from app.runtime.container import AppContainer

router = APIRouter(prefix='/api/v1/inspections', tags=['inspections'])


@router.post('', status_code=202)
async def start_inspection(
    body: StartInspection, background: BackgroundTasks,
    session: AsyncSession = Depends(get_session), services: AppContainer = Depends(get_container),
) -> InspectionReport:
    try:
        report = await start_report(session, body)
    except InspectionBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    background.add_task(execute_report, services, report, host_gate=body.host_gate)
    return report


@router.get('')
async def recent_inspections(response: Response, session: AsyncSession = Depends(get_session)) -> list[RunSummary]:
    response.headers['Cache-Control'] = 'no-store'
    return await list_reports(session)


@router.get('/{run_id}')
async def inspection_report(
    run_id: UUID, response: Response, session: AsyncSession = Depends(get_session),
) -> InspectionReport:
    response.headers['Cache-Control'] = 'no-store'
    report = await get_report(session, run_id)
    if report is None:
        raise HTTPException(status_code=404, detail='该巡检报告不存在或已超出保留范围')
    return report
