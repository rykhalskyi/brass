unit TestUsers;
{$mode objfpc}{$H+}
interface
uses fpcunit, TestRegistry, userservice;
type
  TUserServiceTest = class(TTestCase)
  published
    procedure TestEmptyUsername;
  end;
implementation
procedure TUserServiceTest.TestEmptyUsername;
var
  Svc: TUserService;
begin
  Svc := TUserService.Create;
  try
    if Svc.Validate('') then
      Fail('empty username must be rejected');
  finally
    Svc.Free;
  end;
end;
initialization
  RegisterTest(TUserServiceTest);
end.
