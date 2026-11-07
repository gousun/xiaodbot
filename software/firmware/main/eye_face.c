#include "eye_face.h"
#include <stdlib.h>
#include <string.h>

static const char *const names[EYE_EXPRESSION_COUNT] = {
    "neutral","happy","amused","curious","surprised",
    "comfort","sad","sleepy","thinking","attentive"
};
int eye_expression_from_name(const char *name)
{
    if (name == NULL) return -1;
    for (unsigned i=0;i<EYE_EXPRESSION_COUNT;i++) if(strcmp(name,names[i])==0) return (int)i;
    return -1;
}
static bool rounded(int dx,int dy,int w,int h,int radius)
{
    int ax=abs(dx),ay=abs(dy);
    if(ax>w || ay>h)return false;
    if(ax<=w-radius || ay<=h-radius)return true;
    ax-=w-radius;ay-=h-radius;
    return ax*ax+ay*ay<=radius*radius;
}
static int triangle(uint32_t t,unsigned period,int amplitude)
{
    unsigned p=t%period;
    int scaled=(int)((p*4U*(unsigned)amplitude)/period);
    return scaled<2*amplitude?scaled-amplitude:3*amplitude-scaled;
}
uint16_t eye_face_pixel(unsigned expression,uint32_t time_ms,bool listening,
                        bool speaking,int x,int y)
{
    if(expression>=EYE_EXPRESSION_COUNT)expression=EYE_NEUTRAL;
    if(listening)expression=EYE_ATTENTIVE;
    /* A small upper-left dot follows the real MCU capture state only. */
    if(listening && (x-48)*(x-48)+(y-48)*(y-48)<=16)return 0xF800;
    if(x<24||x>=216||y<72||y>=168)return 0;
    const unsigned blink=time_ms%4600U;
    int openness=100;
    if(blink>=4200U && blink<4520U) {
        int d=abs((int)blink-4360);
        openness=10+d*90/160;
    }
    const int gaze=expression==EYE_THINKING?triangle(time_ms,2800,7):
        expression==EYE_CURIOUS?5:expression==EYE_NEUTRAL?triangle(time_ms,9000,2):0;
    for(int side=0;side<2;side++) {
        int cx=side==0?74:166,cy=120;
        int w=27,h=30;
        if(expression==EYE_SURPRISED){w=29;h=37;}
        if(expression==EYE_CURIOUS){h=side==0?24:36;cy+=side==0?3:-2;}
        if(expression==EYE_COMFORT){w=28;h=20;}
        if(expression==EYE_SAD){h=24;cy+=4;}
        if(expression==EYE_THINKING){w=26;h=21;}
        if(expression==EYE_ATTENTIVE){w=28;h=34;}
        if(expression==EYE_SLEEPY){h=6;cy+=5;}
        if(expression==EYE_AMUSED)cy+=triangle(time_ms,800,3);
        if(speaking && expression!=EYE_SLEEPY)h+=triangle(time_ms,800,1);
        int dx=x-cx-gaze,dy=y-cy;
        h=h*openness/100;if(h<3)h=3;
        if((expression==EYE_HAPPY||expression==EYE_AMUSED) && openness>35) {
            int curve=dx*dx/42-8;
            int thickness=expression==EYE_AMUSED?8:6;
            if(abs(dx)<=w && abs(dy-curve)<=thickness)return 0x07FF;
            if(abs(dx)<=w+2 && abs(dy-curve)<=thickness+2)return 0x0147;
            continue;
        }
        int radius=h<12?h:12;
        bool inside=rounded(dx,dy,w,h,radius);
        if(expression==EYE_SAD && dy<((side==0?-dx:dx)/3-9))inside=false;
        if(inside) {
            if(h>12 && rounded(dx,dy+(expression==EYE_COMFORT?2:0),7,h/2,5))return 0x0023;
            if(h>12 && (dx+11)*(dx+11)+(dy+12)*(dy+12)<10)return 0xBFFF;
            return 0x07FF;
        }
        if(rounded(dx,dy,w+2,h+2,radius+1) &&
           !(expression==EYE_SAD && dy<((side==0?-dx:dx)/3-11)))return 0x0147;
    }
    return 0;
}
