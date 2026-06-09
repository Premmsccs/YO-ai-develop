"""
Alerts route
"""

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from app.db.session import execute_query
from app.core.logger import get_logger

router = APIRouter()
logger = get_logger("alerts")


@router.get("")
async def get_alerts():
    try:
        # execute_query returns list[dict]
        result = execute_query("""
            SELECT 
                SUM(ISNULL(Revenue_generated,0)) AS TotalRevenue,
                SUM(ISNULL(Costs,0)) AS TotalCosts,
                SUM(ISNULL(Revenue_generated,0)) - SUM(ISNULL(Costs,0)) AS Profit,
                COUNT(*) AS TotalProducts,
                AVG(ISNULL(Defect_rates,0)) AS AvgDefectRate
            FROM dbo.supply_chain_data
        """)

        if not result:
            return {"alerts": [{"type": "success", "title": "No Data", "message": "No issues"}]}

        d = result[0]
        alerts = []

        if d["Profit"] < 0:
            alerts.append({
                "type": "critical",
                "title": "Company in Loss",
                "message": f"Profit: ${round(d['Profit'], 2):,}"
            })

        if d["AvgDefectRate"] > 0.05:
            alerts.append({
                "type": "warning",
                "title": "High Defect Rate",
                "message": f"Average defect rate: {round(d['AvgDefectRate'] * 100, 2)}%"
            })

        if len(alerts) == 0:
            alerts.append({
                "type": "success",
                "title": "All Good",
                "message": "No issues"
            })

        logger.info(f"Alerts fetched — {len(alerts)} alert(s) generated")
        return {"alerts": alerts}

    except Exception as err:
        logger.exception(f"Alerts endpoint error: {err}")
        return JSONResponse(status_code=500, content={"error": str(err)})
