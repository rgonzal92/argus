namespace Toolshed.Lending.Controllers;

[ApiController]
[Route("api/stats")]
public class StatsController : ControllerBase
{
    [HttpGet]
    public IActionResult Get(string branch) => Ok();
}
